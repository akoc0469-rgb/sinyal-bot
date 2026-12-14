"""
MEXC vadeli 15 dakikalik KANAL TARAYICI (emir acmaz, API anahtari gerekmez)

- Tum USDT vadeli coinleri tarar, kanal icinde alt-ust gidip gelenleri bulur.
- Desteğe / dirence YAKLASAN ve o yone giden coinler icin erken uyari yollar.
- Kanala yeni giren her coin icin "YENI KANAL" mesaji yollar.
Telegram: TELEGRAM_TOKEN ve TELEGRAM_CHAT_ID ortam degiskenleri.
Calistir: python mexc_signal_scanner.py [--once]      (kurulum: pip install ccxt)
"""
import json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

import ccxt

# ================= AYARLAR =================
MIN_VOLUME = 1_000_000          # 24 saatlik minimum hacim (USDT)
MAX_COINS = 400                 # hacme gore en buyuk kac coin taransin
EXCLUDE = {"SQQQ", "TQQQ", "EWY", "QQQ", "SPY", "IWM"}   # + sonu STOCK olanlar (hisse/ETF vadelileri)
CANDLES, WINDOW = 280, 200      # cekilen mum sayisi (~70 saat), kanal analiz penceresi (~50 saat)
MIN_TOUCHES = 3                 # seviyenin en az kac dokunusu olmali
TOUCH_TOL = 0.004               # dokunuslari ayni seviye sayma toleransi (%0,4)
MIN_SPREAD = 16                 # ilk ve son dokunus arasi en az kac mum (4 saat)
MIN_WIDTH, MAX_WIDTH = 0.015, 0.08   # kanal genisligi
MIN_BOUNCES = 6                 # alt bolge <-> ust bolge arasinda en az kac gecis
MIN_INSIDE = 0.90               # kapanislarin en az %90'i kanal icinde
MAX_DRIFT = 0.3                 # kanal yatay olmali (egim, kanal yuksekliginin en fazla %30'u)
ZONE = 0.30                     # kanalin alt/ust %30'una girince "yaklasiyor" say
ALERT_HOURS = 1                 # ayni coin + yon icin erken uyari bekleme suresi
NEW_HOURS = 2                   # ayni coin icin "yeni kanal" bekleme suresi
TOP_N = 20                      # tek mesajda en fazla kac yeni kanal
# ===========================================

ex = ccxt.mexc({"enableRateLimit": True, "options": {"defaultType": "swap"}})
STATE = "state.json"
try:
    state = {k: v for k, v in json.load(open(STATE)).items() if time.time() - v < 48 * 3600}
except Exception:
    state = {}


def log(msg):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def tg(text):
    log(text)
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=10)
        except Exception as e:
            log(f"Telegram gonderilemedi -> {e}")


def cluster(points):
    """[(deger, mum_idx)] -> [(seviye, dokunus, ilk_idx, son_idx)] en az MIN_TOUCHES dokunuslu seviyeler."""
    groups, cur = [], []
    for p in sorted(points):
        if cur and (p[0] - cur[0][0]) / cur[0][0] > TOUCH_TOL:
            groups.append(cur)
            cur = []
        cur.append(p)
    groups.append(cur)
    return [(sum(v for v, _ in g) / len(g), len(g), min(i for _, i in g), max(i for _, i in g))
            for g in groups if len(g) >= MIN_TOUCHES]


def bounces(closes, sup, res):
    """Fiyatin kanalin alt %25'i ile ust %25'i arasinda kac kez gidip geldigi."""
    zone, count = None, 0
    for c in closes:
        p = (c - sup) / (res - sup)
        z = "lo" if p <= 0.25 else "hi" if p >= 0.75 else None
        if z and zone and z != zone:
            count += 1
        zone = z or zone
    return count


def analyze(symbol, price):
    """Kanal varsa {sup,res,...,side} dondurur, yoksa None. side: LONG/SHORT (yaklasiyor) ya da None."""
    c = ex.fetch_ohlcv(symbol, "15m", limit=CANDLES + 1)[:-1]       # acik mumu at
    n = len(c)
    if n < 60:
        return None
    closes = [x[4] for x in c]
    win = closes[-WINDOW:]
    lows = [(c[i][3], i) for i in range(2, n - 2) if c[i][3] == min(x[3] for x in c[i - 2:i + 3])]
    highs = [(c[i][2], i) for i in range(2, n - 2) if c[i][2] == max(x[2] for x in c[i - 2:i + 3])]
    sups = [s for s in cluster(lows) if s[0] <= price * 1.003]
    ress = [r for r in cluster(highs) if r[0] >= price * 0.997]
    third = len(win) // 3
    drift = abs(sum(win[-third:]) - sum(win[:third])) / third
    best = None
    for sup, sn, sa, sb in sups:                       # en iyi destek-direnc cifti
        for res, rn, ra, rb in ress:
            if res <= sup or not MIN_WIDTH <= (res - sup) / sup <= MAX_WIDTH:
                continue
            if any(b - a < MIN_SPREAD or n - b > WINDOW for a, b in ((sa, sb), (ra, rb))):
                continue                                # seviye zamana yayilmamis ya da eski
            if min(closes[-20:]) < sup * 0.995 or max(closes[-20:]) > res * 1.005:
                continue                                # son mumlar kanalin disinda
            inside = sum(sup * (1 - TOUCH_TOL) <= x <= res * (1 + TOUCH_TOL) for x in win) / len(win)
            if inside < MIN_INSIDE or drift / (res - sup) > MAX_DRIFT:
                continue                                # kanal icinde degil ya da egimli
            if best is None or (sn + rn, inside) > best[0]:
                best = ((sn + rn, inside), sup, sn, res, rn, inside)
    if not best:
        return None
    _, sup, sn, res, rn, inside = best
    b = bounces(win, sup, res)
    if b < MIN_BOUNCES:
        return None
    pos = (price - sup) / (res - sup)
    prev = closes[-4]                                  # 1 saat once
    side = None
    if price >= sup * 0.998 and pos <= ZONE and (price < prev or pos <= 0.05):
        side = "LONG"
    elif price <= res * 1.002 and pos >= 1 - ZONE and (price > prev or pos >= 0.95):
        side = "SHORT"
    return dict(symbol=symbol, price=price, sup=sup, res=res, sn=sn, rn=rn, inside=inside,
                width=(res - sup) / sup, bounces=b, pos=pos * 100, side=side)


def discover():
    """Hacmi yeterli tum USDT vadeli coinler [(sembol, fiyat)], hacme gore buyukten kucuge."""
    tickers, rows = ex.fetch_tickers(), []
    for sym, m in ex.markets.items():
        base = m.get("base") or ""
        if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT") or m.get("active") is False:
            continue
        if base.endswith("STOCK") or base in EXCLUDE:
            continue
        t = tickers.get(sym)
        if t and t.get("last") and (t.get("quoteVolume") or 0) >= MIN_VOLUME:
            rows.append((t["quoteVolume"], sym, t["last"]))
    return [(s, p) for _, s, p in sorted(rows, reverse=True)[:MAX_COINS]]


def alert_text(a):
    name = a["symbol"].split(":")[0]
    if a["side"] == "LONG":
        head, dist = f"{name} DESTEGE YAKLASIYOR (LONG adayi)", (a["price"] - a["sup"]) / a["price"]
    else:
        head, dist = f"{name} DIRENCE YAKLASIYOR (SHORT adayi)", (a["res"] - a["price"]) / a["price"]
    return (f"{head}\nFiyat: {a['price']:.6g} | Seviyeye uzaklik: %{dist * 100:.2f}\n"
            f"Destek {a['sup']:.6g} ({a['sn']} dokunus) | Direnc {a['res']:.6g} ({a['rn']} dokunus)\n"
            f"Kanal %{a['width'] * 100:.1f} | {a['bounces']} gidip gelme | kapanislarin %{a['inside'] * 100:.0f}'i icinde")


def scan():
    log("Tarama basladi")
    try:
        coins = discover()
    except Exception as e:
        return log(f"Coin listesi alinamadi -> {e}")
    log(f"{len(coins)} coin taraniyor")
    found = []
    for sym, price in coins:
        try:
            a = analyze(sym, price)
        except Exception as e:
            log(f"{sym}: hata -> {e}")
            continue
        if a:
            found.append(a)
    found.sort(key=lambda a: a["sn"] + a["rn"] + a["bounces"], reverse=True)
    now = time.time()

    for a in found:
        if a["side"] is None and 40 <= a["pos"] <= 60:          # ortaya donunce uyariyi yeniden kur
            state.pop(f"a|{a['symbol']}|LONG", None)
            state.pop(f"a|{a['symbol']}|SHORT", None)
    for a in found:                                              # erken uyari
        key = f"a|{a['symbol']}|{a['side']}"
        if a["side"] and now - state.get(key, 0) >= ALERT_HOURS * 3600:
            state[key] = now
            tg(alert_text(a))

    new = [a for a in found if now - state.get(f"n|{a['symbol']}", 0) >= NEW_HOURS * 3600][:TOP_N]
    if new:                                                      # kanala yeni giren coinler
        lines = ["YENI KANAL BULUNDU:"]
        for a in new:
            state[f"n|{a['symbol']}"] = now
            where = "destege yakin" if a["pos"] <= 30 else "dirence yakin" if a["pos"] >= 70 else "ortada"
            lines.append(f"{a['symbol'].split(':')[0]} | {where} (%{a['pos']:.0f}) | destek {a['sup']:.6g} "
                         f"direnc {a['res']:.6g} | kanal %{a['width'] * 100:.1f} | {a['bounces']} gidip gelme")
        tg("\n".join(lines))
    if not found:
        log("Su an kriterlere uyan kanal yok.")
    try:
        json.dump(state, open(STATE, "w"))
    except Exception as e:
        log(f"State kaydedilemedi -> {e}")


if __name__ == "__main__":
    ex.load_markets()
    if "--once" in sys.argv:
        scan()
    else:
        while True:
            scan()
            time.sleep(900 - time.time() % 900 + 5)
