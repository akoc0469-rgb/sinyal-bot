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
MIN_QUOTE_VOLUME = 3_000_000   # 24 saatlik minimum hacim (USDT). 50x'te hacimsiz coin tehlikeli
MAX_COINS = 200                # hacme gore en buyuk kac coin taransin
TOP_N = 10                     # listede en iyi kac coin gosterilsin

TIMEFRAME = "15m"

LOOKBACK = 200                 # ~50 saat
MIN_TOUCHES = 3                # guclu seviye icin en az dokunus
LEVEL_TOL = 0.004              # seviye kumeleme toleransi
ENTRY_TOL = 0.003              # seviye secerken tolerans (fiyat seviyenin biraz altina inse de seviye gecerli)
MIN_WIDTH, MAX_WIDTH = 0.02, 0.08
MIN_BOUNCES = 2                # alt bolge <-> ust bolge arasinda en az kac gecis
BOUNCE_WINDOW = 120            # gidip gelme icin bakilan mum sayisi (~30 saat)

APPROACH_ZONE = 0.30           # kanalin alt/ust %30'una girince "yaklasiyor" uyarisi ver
MOMENTUM_CANDLES = 4           # fiyat yonunu anlamak icin kac mum geriye bakilsin (4 mum = 1 saat)

COOLDOWN_HOURS = 3             # ayni coin+yon icin tekrar sinyal verme suresi
WATCHLIST_TELEGRAM_HOURS = 4   # siralama listesini Telegram'a kac saatte bir yolla (None = yollama)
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


def cluster(values):
    """Yakin pivotlari grupla -> [(seviye, dokunus_sayisi)] (en az MIN_TOUCHES)."""
    values = sorted(values)
    groups, cur = [], []
    for v in values:
        if cur and (v - cur[0]) / cur[0] > LEVEL_TOL:
            groups.append(cur)
            cur = []
        cur.append(v)
    if cur:
        groups.append(cur)
    return [(sum(g) / len(g), len(g)) for g in groups if len(g) >= MIN_TOUCHES]


def find_levels(candles):
    highs = [c[2] for c in candles]
    lows = [c[3] for c in candles]
    n = len(candles)
    piv_hi = [highs[i] for i in range(2, n - 2) if highs[i] == max(highs[i - 2:i + 3])]
    piv_lo = [lows[i] for i in range(2, n - 2) if lows[i] == min(lows[i - 2:i + 3])]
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
    sup_levels, res_levels = find_levels(candles)

    sups = [s for s in sup_levels if s[0] <= price * (1 + ENTRY_TOL)]
    ress = [r for r in res_levels if r[0] >= price * (1 - ENTRY_TOL)]
    if not sups or not ress:
        return None
    (sup, sup_n), (res, res_n) = max(sups), min(ress)
    if res <= sup:
        return None
    width = (res - sup) / sup
    if not (MIN_WIDTH <= width <= MAX_WIDTH):
        return None
    closes = [c[4] for c in candles]
    if min(closes[-20:]) < sup * 0.995 or max(closes[-20:]) > res * 1.005:
        return None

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
                bounces=bounces, score=bounces * 2 + sup_n + res_n, pos=pos * 100)


def discover():
    """Hacmi yeterli tum USDT vadeli coinler: [(sembol, son_fiyat)]"""
    tickers = ex.fetch_tickers()
    rows = []
    for sym, m in ex.markets.items():
        if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT"):
            continue
        if m.get("active") is False:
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
        f"Kanalda {a['bounces']} kez alt-ust gidip gelmis (puan {a['score']})"
    )


def scan():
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
        log("SINYAL\n" + msg)
        telegram(msg)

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
