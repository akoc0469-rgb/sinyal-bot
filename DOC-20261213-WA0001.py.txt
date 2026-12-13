"""
MEXC vadeli - 15 dakikalik KANAL TARAYICI + SINYAL (emir ACMAZ, API anahtari GEREKMEZ)

Ne yapar:
1) MEXC'teki tum USDT vadeli coinleri bulur, hacmi dusukleri eler.
2) Kanal icinde alt-ust gidip gelen coinleri secer:
   - guclu destek ve direnc (en az MIN_TOUCHES dokunus)
   - kanal genisligi %2-%8, son 20 kapanis kanal icinde
   - fiyat kanalin altina/ustune en az MIN_BOUNCES kez gidip gelmis
3) Puanlayip siralar (gidip gelme + dokunus sayisi), en iyi TOP_N coini listeler.
4) Fiyat destege/dirence DOGRU GIDIYORSA ve kanalin alt/ust %30'una girdiyse ERKEN UYARI verir
   (sekmeden once). Zaten sekmis coinler icin uyari vermez.
   Kaldirac, stop ve kar al VERMEZ: onlari sen belirlersin. Mesajda destek/direnc seviyeleri yazar.

KURULUM:  pip install ccxt
TELEGRAM (istege bagli): TELEGRAM_TOKEN ve TELEGRAM_CHAT_ID ortam degiskenleri.
CALISTIR: python mexc_signal_scanner.py          (surekli dongu)
          python mexc_signal_scanner.py --once   (bir kez tara ve cik, GitHub Actions icin)
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import ccxt

# ================== AYARLAR ==================
MIN_QUOTE_VOLUME = 1_000_000   # 24 saatlik minimum hacim (USDT)
MAX_COINS = 400                # hacme gore en buyuk kac coin taransin
TOP_N = 20                     # listede en iyi kac coin gosterilsin
EXCLUDE_STOCKS = True          # hisse/ETF vadelilerini (...STOCK, SQQQ, EWY gibi) tarama disi birak
EXCLUDE_BASES = {"SQQQ", "TQQQ", "EWY", "QQQ", "SPY", "IWM"}

TIMEFRAME = "15m"

LOOKBACK = 280                 # ~70 saat
MIN_TOUCHES = 3                # guclu seviye icin en az dokunus
LEVEL_TOL = 0.004              # seviye kumeleme toleransi
ENTRY_TOL = 0.003              # seviye secerken tolerans (fiyat seviyenin biraz altina inse de seviye gecerli)
MIN_WIDTH, MAX_WIDTH = 0.015, 0.08
MIN_BOUNCES = 6                # alt bolge <-> ust bolge arasinda en az kac gecis
BOUNCE_WINDOW = 200            # gidip gelme icin bakilan mum sayisi (~50 saat)

# --- kanal kalite kontrolleri ---
CONTAIN_WINDOW = 200           # son kac mumun kapanisi kanal icinde olmali (~50 saat)
MIN_CONTAIN = 0.90             # bu mumlarin en az %90'i destek-direnc arasinda kalmis olmali
MAX_DRIFT = 0.3                # kanal yatay olmali: baslangic ve son ortalama farki kanal yuksekliginin yarisini gecmesin
MIN_SPREAD = 16                # ayni seviyenin ilk ve son dokunusu arasi en az 16 mum (4 saat), tek anda olusan sahte seviye olmasin
STALE_CANDLES = 200            # seviyenin son dokunusu en fazla 200 mum (50 saat) onceye ait olsun

APPROACH_ZONE = 0.30           # kanalin alt/ust %30'una girince "yaklasiyor" uyarisi ver
MOMENTUM_CANDLES = 4           # fiyat yonunu anlamak icin kac mum geriye bakilsin (4 mum = 1 saat)

COOLDOWN_HOURS = 3             # ayni coin+yon icin tekrar sinyal verme suresi
WATCHLIST_TELEGRAM_HOURS = None  # eski periyodik liste kapali: artik her yeni kanal coini icin ayri mesaj geliyor
USDT_D_COINS = 30               # USDT.D vekili icin kullanilacak en buyuk coin sayisi
USDT_D_MIN_POINTS = 64           # gercek USDT.D icin en az kac olcum birikmeli (~16 saat)
USDT_D_HISTORY_MAX = 240       # en fazla kac olcum saklansin (~60 saat)
USDT_D_DESTEK = None           # istersen TradingView'daki USDT.D destegini elle yaz (ornek 6.35), None = bot kendi hesaplasin
USDT_D_DIRENC = None           # istersen TradingView'daki USDT.D direncini elle yaz (ornek 6.55)
USDT_D_MIN_RANGE = 0.003       # vekil endeksin son ~50 saatlik araligi bundan darsa 'belirsiz' say
NEW_COIN_HOURS = 12            # kanalda bulunan her coin icin, bu kadar saatte bir 'yeni kanal' mesaji gonder
# =============================================

STATE_FILE = "state.json"
ex = ccxt.mexc({"enableRateLimit": True, "options": {"defaultType": "swap"}})


def log(msg):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return {tuple(k.split("|")): v for k, v in json.load(f).items()}
    except Exception:
        return {}


def save_state():
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({"|".join(k): v for k, v in state.items()}, f)
    except Exception as e:
        log(f"State kaydedilemedi -> {e}")


CLOSES = {}        # coin -> 15m kapanislar (bu taramada), USDT.D vekili icin
D_STATE = None     # USDT.D vekilinin durumu
state = load_state()   # (coin, yon) -> son sinyal zamani ; ("_watchlist","t") -> son liste zamani


def telegram(text):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                               data=data, timeout=10)
    except Exception as e:
        log(f"Telegram gonderilemedi -> {e}")


def cluster(points):
    """points = [(deger, mum_indeksi)] -> [(seviye, dokunus, ilk_idx, son_idx)] (en az MIN_TOUCHES dokunus)."""
    points = sorted(points)
    groups, cur = [], []
    for p in points:
        if cur and (p[0] - cur[0][0]) / cur[0][0] > LEVEL_TOL:
            groups.append(cur)
            cur = []
        cur.append(p)
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        if len(g) >= MIN_TOUCHES:
            idx = [i for _, i in g]
            out.append((sum(v for v, _ in g) / len(g), len(g), min(idx), max(idx)))
    return out


def find_levels(candles):
    highs = [c[2] for c in candles]
    lows = [c[3] for c in candles]
    n = len(candles)
    piv_hi = [(highs[i], i) for i in range(2, n - 2) if highs[i] == max(highs[i - 2:i + 3])]
    piv_lo = [(lows[i], i) for i in range(2, n - 2) if lows[i] == min(lows[i - 2:i + 3])]
    return cluster(piv_lo), cluster(piv_hi)


def count_bounces(closes, sup, res):
    """Fiyatin kanalin alt %25'i ile ust %25'i arasinda kac kez gidip geldigi."""
    rng = res - sup
    zone, bounces = None, 0
    for c in closes:
        p = (c - sup) / rng
        z = "low" if p <= 0.25 else "high" if p >= 0.75 else None
        if z and zone and z != zone:
            bounces += 1
        if z:
            zone = z
    return bounces


def analyze(symbol, price):
    """Kanalda alt-ust gidip gelen coin degilse None. Degilse puan + (varsa) sinyal yonu."""
    candles = ex.fetch_ohlcv(symbol, TIMEFRAME, limit=LOOKBACK + 1)[:-1]  # acik mumu at
    if len(candles) < 60:
        return None
    CLOSES[symbol] = [c[4] for c in candles]
    sup_levels, res_levels = find_levels(candles)

    sups = [s for s in sup_levels if s[0] <= price * (1 + ENTRY_TOL)]
    ress = [r for r in res_levels if r[0] >= price * (1 - ENTRY_TOL)]
    if not sups or not ress:
        return None
    # Tum destek/direnc ciftlerini dene, kalite kontrollerini gecen en iyi kanali sec
    n = len(candles)
    closes = [c[4] for c in candles]
    win = closes[-CONTAIN_WINDOW:]
    third = max(10, len(win) // 3)
    best = None
    for sup, sup_n, sup_a, sup_b in sups:
        for res, res_n, res_a, res_b in ress:
            if res <= sup:
                continue
            width = (res - sup) / sup
            if not (MIN_WIDTH <= width <= MAX_WIDTH):
                continue
            if any(last - first < MIN_SPREAD or n - last > STALE_CANDLES
                   for first, last in ((sup_a, sup_b), (res_a, res_b))):
                continue                                    # seviye zamana yayilmamis ya da eski
            if min(closes[-20:]) < sup * 0.995 or max(closes[-20:]) > res * 1.005:
                continue                                    # son mumlar kanalin disinda
            inside = sum(1 for c in win if sup * (1 - LEVEL_TOL) <= c <= res * (1 + LEVEL_TOL)) / len(win)
            if inside < MIN_CONTAIN:
                continue                                    # kapanislarin cogu kanal icinde degil
            drift = abs(sum(win[-third:]) / third - sum(win[:third]) / third) / (res - sup)
            if drift > MAX_DRIFT:
                continue                                    # kanal yatay degil, trend var
            rank = (sup_n + res_n, inside)
            if best is None or rank > best[0]:
                best = (rank, sup, sup_n, res, res_n, inside, width)
    if best is None:
        return None
    _, sup, sup_n, res, res_n, inside, width = best

    bounces = count_bounces(closes[-BOUNCE_WINDOW:], sup, res)
    if bounces < MIN_BOUNCES:
        return None

    # ERKEN UYARI: fiyat kanalin alt/ust bolgesine girmis VE o yone dogru gidiyor (henuz sekmemis)
    pos = (price - sup) / (res - sup)
    prev = closes[-MOMENTUM_CANDLES]
    side = None
    if price >= sup * 0.998 and pos <= APPROACH_ZONE and (price < prev or pos <= 0.05):
        side = "LONG"
    elif price <= res * 1.002 and pos >= 1 - APPROACH_ZONE and (price > prev or pos >= 0.95):
        side = "SHORT"

    return dict(symbol=symbol, price=price, sup=sup, res=res, width=width, side=side,
                bounces=bounces, score=bounces * 2 + sup_n + res_n + round(inside * 10), pos=pos * 100,
                sup_n=sup_n, res_n=res_n, inside=inside)


def usdt_d_proxy():
    """USDT.D vekili: MEXC'teki en buyuk coinlerden bir 'piyasa endeksi' kurar (BTC %50, ETH %15, kalan coinler %35),
    USDT.D bu endeksin tersi gibi davranir. Endeksin tersinin son ~50 saatlik araliktaki konumunu dondurur (0=destek, 1=direnc)."""
    names = list(CLOSES.keys())[:USDT_D_COINS]
    series = {n: CLOSES[n] for n in names if len(CLOSES[n]) >= 100}
    if len(series) < 8:
        return None
    L = min(len(v) for v in series.values())
    norm = {n: [c / v[-L] for c in v[-L:]] for n, v in series.items()}
    btc, eth = "BTC/USDT:USDT", "ETH/USDT:USDT"
    others = [n for n in norm if n not in (btc, eth)]
    idx = []
    for t in range(L):
        base = sum(norm[n][t] for n in others) / len(others)
        if btc in norm and eth in norm:
            idx.append(0.5 * norm[btc][t] + 0.15 * norm[eth][t] + 0.35 * base)
        else:
            idx.append(base)
    d = [1 / v for v in idx]
    lo, hi = min(d), max(d)
    if (hi - lo) / lo < USDT_D_MIN_RANGE:
        return None
    return dict(pos=(d[-1] - lo) / (hi - lo), kaynak="vekil", deger=None)


def fetch_usdt_d():
    """CoinGecko'dan gercek USDT dominansi (yuzde). Alinamazsa None."""
    try:
        req = urllib.request.Request("https://api.coingecko.com/api/v3/global",
                                     headers={"accept": "application/json", "user-agent": "Mozilla/5.0"})
        key = os.getenv("COINGECKO_KEY")
        if key:
            req.add_header("x-cg-demo-api-key", key)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        return float(data["data"]["market_cap_percentage"]["usdt"])
    except Exception as e:
        log(f"CoinGecko USDT.D alinamadi -> {e}")
        return None


def d_history():
    return sorted(int(k[1]) for k in state if k[0] == "_dhist")


def record_d(value):
    """Gercek USDT.D olcumunu ~15 dakikada bir sakla (state.json icinde, cache ile kalici)."""
    now = time.time()
    hist = d_history()
    if not hist or now - hist[-1] >= 14 * 60:
        state[("_dhist", str(int(now)))] = value
        hist.append(int(now))
    for ts in hist[:-USDT_D_HISTORY_MAX]:
        state.pop(("_dhist", str(ts)), None)


def usdt_d_state():
    """Once gercek USDT.D (CoinGecko). Elle seviye varsa onu, yoksa biriken gecmisi kullanir.
    Yeterli gecmis yoksa MEXC'ten turetilen vekile duser."""
    real = fetch_usdt_d()
    if real is not None:
        record_d(real)
        if USDT_D_DESTEK is not None and USDT_D_DIRENC is not None and USDT_D_DIRENC > USDT_D_DESTEK:
            pos = (real - USDT_D_DESTEK) / (USDT_D_DIRENC - USDT_D_DESTEK)
            return dict(pos=min(1.0, max(0.0, pos)), kaynak=f"gercek %{real:.2f}, el ile seviye", deger=real)
        vals = [state[("_dhist", str(ts))] for ts in d_history()]
        if len(vals) >= USDT_D_MIN_POINTS:
            lo, hi = min(vals), max(vals)
            if (hi - lo) / lo >= 0.005:
                return dict(pos=(real - lo) / (hi - lo), kaynak=f"gercek %{real:.2f}", deger=real)
        log(f"Gercek USDT.D gecmisi birikiyor ({len(vals)}/{USDT_D_MIN_POINTS}), simdilik vekil kullaniliyor")
    return usdt_d_proxy()


def d_head():
    return f"USDT.D ({D_STATE['kaynak']}): {d_zone()} (%{D_STATE['pos']*100:.0f})"


def d_zone():
    if not D_STATE:
        return None
    pos = D_STATE["pos"]
    return "destekte" if pos <= 0.25 else "direncte" if pos >= 0.75 else "ortada"


def d_text(side):
    """Coin yonuyle USDT.D vekilinin uyumu (mesaj satiri)."""
    z = d_zone()
    if z is None:
        return ""
    head = d_head()
    if side == "SHORT" and z == "destekte":
        return head + " -> GUCLU SHORT uyumu (USDT.D yukari donerse coinler duser)"
    if side == "LONG" and z == "direncte":
        return head + " -> GUCLU LONG uyumu (USDT.D asagi donerse coinler yukselir)"
    if side == "SHORT" and z == "direncte":
        return head + " -> ZAYIF (USDT.D dusebilir, coinler yukselebilir)"
    if side == "LONG" and z == "destekte":
        return head + " -> ZAYIF (USDT.D yukselebilir, coinler dusebilir)"
    return head


def d_tag(pos_pct):
    """Kanal listesindeki coin icin kisa USDT.D etiketi."""
    side = "LONG" if pos_pct <= 30 else "SHORT" if pos_pct >= 70 else None
    z = d_zone()
    if side is None or z is None:
        return ""
    if (side == "SHORT" and z == "destekte") or (side == "LONG" and z == "direncte"):
        return " | USDT.D: GUCLU"
    if (side == "SHORT" and z == "direncte") or (side == "LONG" and z == "destekte"):
        return " | USDT.D: ZAYIF"
    return ""


def discover():
    """Hacmi yeterli tum USDT vadeli coinler: [(sembol, son_fiyat)]"""
    tickers = ex.fetch_tickers()
    rows = []
    for sym, m in ex.markets.items():
        if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT"):
            continue
        if m.get("active") is False:
            continue
        base = m.get("base") or ""
        if EXCLUDE_STOCKS and (base.endswith("STOCK") or base in EXCLUDE_BASES):
            continue
        t = tickers.get(sym)
        if not t or not t.get("last"):
            continue
        vol = t.get("quoteVolume") or 0
        if vol >= MIN_QUOTE_VOLUME:
            rows.append((vol, sym, t["last"]))
    rows.sort(reverse=True)
    return [(s, p) for _, s, p in rows[:MAX_COINS]]


def format_signal(a):
    name = a["symbol"].split(":")[0]
    if a["side"] == "LONG":
        head = f"{name} DESTEGE YAKLASIYOR (LONG adayi)"
        dist = (a["price"] - a["sup"]) / a["price"] * 100
        line = f"Destege uzaklik: %{dist:.2f}"
    else:
        head = f"{name} DIRENCE YAKLASIYOR (SHORT adayi)"
        dist = (a["res"] - a["price"]) / a["price"] * 100
        line = f"Dirence uzaklik: %{dist:.2f}"
    return (
        f"{head}\n"
        f"Fiyat: {a['price']:.6g}\n"
        f"{line}\n"
        f"Destek {a['sup']:.6g} | Direnc {a['res']:.6g} | Kanal %{a['width']*100:.1f}\n"
        f"Destek {a['sup_n']} dokunus | Direnc {a['res_n']} dokunus\n"
        f"Kanalda {a['bounces']} kez alt-ust gidip gelmis | Kapanislarin %{a['inside']*100:.0f}'i kanal icinde (puan {a['score']})"
    )


def scan():
    global D_STATE
    CLOSES.clear()
    log("Tarama basladi")
    try:
        coins = discover()
    except Exception as e:
        log(f"Coin listesi alinamadi -> {e}")
        return
    log(f"{len(coins)} coin taraniyor (hacim >= {MIN_QUOTE_VOLUME:,})")

    found = []
    for symbol, price in coins:
        try:
            a = analyze(symbol, price)
        except Exception as e:
            log(f"{symbol}: hata -> {e}")
            continue
        if a:
            found.append(a)

    found.sort(key=lambda a: a["score"], reverse=True)

    D_STATE = usdt_d_state()
    log(d_head() if D_STATE else "USDT.D hesaplanamadi")

    for a in found:                                    # kanalin ortasina donen coinin uyarisini yeniden kur
        if a["side"] is None and 40 <= a["pos"] <= 60:
            state.pop((a["symbol"], "LONG"), None)
            state.pop((a["symbol"], "SHORT"), None)

    for a in found:                                    # yaklasanlar: erken uyari
        if not a["side"]:
            continue
        key = (a["symbol"], a["side"])
        if time.time() - state.get(key, 0) < COOLDOWN_HOURS * 3600:
            continue
        state[key] = time.time()
        msg = format_signal(a)
        dn = d_text(a["side"])
        if dn:
            msg += "\n" + dn
        log("SINYAL\n" + msg)
        telegram(msg)

    new = [a for a in found if time.time() - state.get((a["symbol"], "LISTED"), 0) >= NEW_COIN_HOURS * 3600]
    if new:                                            # kanalda bulunan coinler: her biri icin haber ver
        lines = ["YENI KANAL BULUNDU:"]
        if D_STATE:
            lines.append(d_head())
        for a in new[:TOP_N]:
            state[(a["symbol"], "LISTED")] = time.time()
            where = "destege yakin" if a["pos"] <= 30 else "dirence yakin" if a["pos"] >= 70 else "ortada"
            lines.append(f"{a['symbol'].split(':')[0]} | {where} (%{a['pos']:.0f}) | "
                         f"destek {a['sup']:.6g} direnc {a['res']:.6g} | kanal %{a['width']*100:.1f} | "
                         f"{a['bounces']} gidip gelme" + d_tag(a["pos"]))
        log("\n".join(lines))
        telegram("\n".join(lines))

    top = found[:TOP_N]                                # siralama listesi
    if top:
        lines = ["Kanalda alt-ust gidip gelen coinler (puana gore):"]
        for i, a in enumerate(top, 1):
            where = "destege yakin" if a["pos"] <= 30 else "dirence yakin" if a["pos"] >= 70 else "ortada"
            lines.append(f"{i}. {a['symbol'].split(':')[0]} | {where} (%{a['pos']:.0f}) | "
                         f"destek {a['sup']:.6g} direnc {a['res']:.6g} | kanal %{a['width']*100:.1f} | puan {a['score']}")
        text = "\n".join(lines)
        log(text)
        h = WATCHLIST_TELEGRAM_HOURS
        if h and time.time() - state.get(("_watchlist", "t"), 0) >= h * 3600:
            state[("_watchlist", "t")] = time.time()
            telegram(text)
    else:
        log("Su an kriterlere uyan kanal yok.")
    save_state()


def main():
    log("Kanal tarayici basladi (emir acmaz)")
    ex.load_markets()
    if "--once" in sys.argv:          # GitHub Actions: bir kez tara ve cik
        scan()
        return
    while True:
        scan()
        time.sleep(900 - (time.time() % 900) + 5)     # sonraki 15 dk mumunun kapanisi


if __name__ == "__main__":
    main()
