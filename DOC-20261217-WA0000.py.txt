"""
MEXC vadeli 15 dakikalik KANAL TARAYICI (emir acmaz, API anahtari gerekmez)

- Tum USDT vadeli coinleri tarar: yatay ve capraz (yukselen/dusen) kanallari bulur.
- Desteğe / dirence YAKLASAN ve o yone giden coinler icin erken uyari yollar.
- Kanala yeni giren her coin icin "YENI KANAL" mesaji yollar.
Telegram: TELEGRAM_TOKEN ve TELEGRAM_CHAT_ID ortam degiskenleri.
Calistir: python mexc_signal_scanner.py [--once]      (kurulum: pip install ccxt)
"""
import json, math, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

import ccxt

# ================= AYARLAR =================
MIN_VOLUME = 100_000            # 24 saatlik minimum hacim (USDT)
MAX_COINS = 1500                # hacme gore en buyuk kac coin taransin
EXCLUDE = {"SQQQ", "TQQQ", "EWY", "QQQ", "SPY", "IWM",          # ETF
           "NGAS", "OIL", "USOIL", "UKOIL", "BRENT", "WTI", "XAU", "XAG", "GOLD", "SILVER", "COPPER", "PLATINUM"}  # emtia
# + adi STOCK ile biten hisse vadelileri de taranmaz. Kripto olmayan baska bir sey gorursen buraya adini ekle.
CANDLES, WINDOW = 280, 200      # cekilen mum sayisi (~70 saat), kanal analiz penceresi (~50 saat)
MIN_TOUCHES = 3                 # seviyenin en az kac dokunusu olmali
TOUCH_TOL = 0.004               # dokunuslari ayni seviye sayma toleransi (%0,4)
MIN_SPREAD = 16                 # ilk ve son dokunus arasi en az kac mum (4 saat)
MIN_WIDTH, MAX_WIDTH = 0.015, 0.08   # kanal genisligi
MIN_BOUNCES = 6                 # alt bolge <-> ust bolge arasinda en az kac gecis
MIN_INSIDE = 0.90               # kapanislarin en az %90'i kanal icinde
MAX_DRIFT = 0.3                 # yatay kanalda egim, kanal yuksekliginin en fazla %30'u
SLOPE_MIN, SLOPE_MAX = 0.01, 0.12    # capraz kanal: 50 saatteki toplam egim (%1 ile %12 arasi)
SLOPE_BOUNCES = 8               # capraz kanal icin en az gidip gelme
SLOPE_TOUCHES = 5               # capraz kanalda her cizgiye en az dokunus (egimli cizgi uydurmaya daha acik oldugu icin yataydan sıkı)
SLOPE_HEIGHTS = 3.0             # capraz kanalda 50 saatlik toplam egim, kanal yuksekliginin en fazla 3 kati (fazlasi kanal degil, trend)
SLOPE_CROSS = 22                # capraz kanalda fiyatin trend cizgisini en az kac kez kesmesi
CONS_LO = 0.35                  # egimin iki yarida tutarliligi (alt oran)
AMP_LO, AMP_HI = 0.6, 1.67      # iki yarimin genlik orani (genisleyen/daralan kama ve ucgenleri ele)
ZONE = 0.30                     # kanalin alt/ust %30'una girince "yaklasiyor" say
ALERT_HOURS = 4                 # ayni coin + yon icin erken uyari en erken kac saat sonra tekrarlansin
NEW_GAP_HOURS = 3               # "yeni kanal": coin bu kadar saat kanal listesinde gorunmediyse yeniden 'yeni' say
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


def cluster(points, min_t):
    """[(deger, mum_idx)] -> [(seviye, dokunus, ilk_idx, son_idx)] en az MIN_TOUCHES dokunuslu seviyeler."""
    groups, cur = [], []
    for p in sorted(points):
        if cur and (p[0] - cur[0][0]) / cur[0][0] > TOUCH_TOL:
            groups.append(cur)
            cur = []
        cur.append(p)
    groups.append(cur)
    return [(sum(v for v, _ in g) / len(g), len(g), min(i for _, i in g), max(i for _, i in g))
            for g in groups if len(g) >= min_t]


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


def find(H, L, C, price, min_bounces, min_t=MIN_TOUCHES):
    """Yatay kanal ara (H,L,C = yuksek/dusuk/kapanis listeleri). Bulursa sozluk, yoksa None."""
    n = len(C)
    win = C[-WINDOW:]
    lows = [(L[i], i) for i in range(2, n - 2) if L[i] == min(L[i - 2:i + 3])]
    highs = [(H[i], i) for i in range(2, n - 2) if H[i] == max(H[i - 2:i + 3])]
    sups = [s for s in cluster(lows, min_t) if s[0] <= price * 1.003]
    ress = [r for r in cluster(highs, min_t) if r[0] >= price * 0.997]
    third = len(win) // 3
    drift = abs(sum(win[-third:]) - sum(win[:third])) / third
    h = len(win) // 2
    q = lambda v, p: sorted(v)[int(p * (len(v) - 1))]
    r1 = q(win[:h], .9) - q(win[:h], .1)
    r2 = q(win[h:], .9) - q(win[h:], .1)
    if r2 <= 0 or not AMP_LO <= r1 / r2 <= AMP_HI:
        return None                                     # genlik iki yarida cok farkli: kama / ucgen, kanal degil
    best = None
    for sup, sn, sa, sb in sups:                       # en iyi destek-direnc cifti
        for res, rn, ra, rb in ress:
            if res <= sup or not MIN_WIDTH <= (res - sup) / sup <= MAX_WIDTH:
                continue
            if any(b - a < MIN_SPREAD or n - b > WINDOW for a, b in ((sa, sb), (ra, rb))):
                continue                                # seviye zamana yayilmamis ya da eski
            if min(C[-20:]) < sup * 0.995 or max(C[-20:]) > res * 1.005:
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
    if b < min_bounces:
        return None
    pos = (price - sup) / (res - sup)
    if not -0.02 <= pos <= 1.02:
        return None                                    # fiyat kanalin disinda (kirilim), kanal sayma
    prev = C[-4]                                       # 1 saat once
    side = None
    if price >= sup * 0.998 and pos <= ZONE and (price < prev or pos <= 0.05):
        side = "LONG"
    elif price <= res * 1.002 and pos >= 1 - ZONE and (price > prev or pos >= 0.95):
        side = "SHORT"
    return dict(sup=sup, res=res, sn=sn, rn=rn, inside=inside, width=(res - sup) / sup,
                bounces=b, pos=pos * 100, side=side)


def linfit(y):
    """En kucuk kareler dogrusu: (egim, baslangic)."""
    n = len(y)
    mx, my = (n - 1) / 2, sum(y) / n
    b = sum((i - mx) * (v - my) for i, v in enumerate(y)) / sum((i - mx) ** 2 for i in range(n))
    return b, my - b * mx


def sloped(H, L, C, price):
    """Capraz kanal ara: egimi cikarip yatay kanala cevir, ayni sıkı kontrolleri uygula."""
    w = min(WINDOW, len(C))
    H, L, C = H[-w:], L[-w:], C[-w:]
    logc = [math.log(x) for x in C]
    b, a = linfit(logc)
    if not SLOPE_MIN <= abs(b * (w - 1)) <= SLOPE_MAX:
        return None                                     # cok yatay (yatay kanal arar) ya da cok dik
    h = w // 2
    for bi in (linfit(logc[:h])[0], linfit(logc[h:])[0]):
        if bi * b <= 0 or not CONS_LO <= abs(bi / b) <= 3:
            return None                                 # egim her yarida ayni degil (seviye atlamasi, ivmelenme)
    resid = [x - (a + b * i) for i, x in enumerate(logc)]
    if sum(resid[i] * resid[i + 1] < 0 for i in range(w - 1)) < SLOPE_CROSS:
        return None                                     # fiyat trend cizgisini yeterince kesmiyor (surekli tek yana gidiyor)
    T = [math.exp(a + b * i) for i in range(w)]
    Hn, Ln, Cn = ([x / t for x, t in zip(v, T)] for v in (H, L, C))
    t_now = math.exp(a + b * w)                         # su anki mumda trend cizgisinin degeri
    r = find(Hn, Ln, Cn, price / t_now, SLOPE_BOUNCES, SLOPE_TOUCHES)
    if not r or abs(b * (w - 1)) > SLOPE_HEIGHTS * r["width"]:
        return None                                     # kanal bulunamadi ya da egim kanal yuksekligine gore cok dik (trend)
    r["sup"], r["res"] = r["sup"] * t_now, r["res"] * t_now
    r["kind"] = "yukselen" if b > 0 else "dusen"
    r["slope_hr"] = b * 4                               # saatlik egim (4 mum)
    return r


def analyze(symbol, price):
    """Kanal varsa sozluk dondurur, yoksa None. side: LONG/SHORT (yaklasiyor) ya da None."""
    c = ex.fetch_ohlcv(symbol, "15m", limit=CANDLES + 1)[:-1]       # acik mumu at
    if len(c) < 60:
        return None
    H, L, C = ([x[i] for x in c] for i in (2, 3, 4))
    if min(L) <= 0:
        return None                                                 # bozuk veri
    r = find(H, L, C, price, MIN_BOUNCES)
    if r:
        r.update(kind="yatay", slope_hr=0.0)
    else:
        r = sloped(H, L, C, price)
    return dict(r, symbol=symbol, price=price) if r else None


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


def kind_text(a):
    if a["kind"] == "yatay":
        return "Yatay kanal"
    return f"{'Yukselen' if a['kind'] == 'yukselen' else 'Dusen'} kanal (saatte %{a['slope_hr'] * 100:+.2f})"


def alert_text(a):
    name = a["symbol"].split(":")[0]
    if a["side"] == "LONG":
        head, dist = f"{name} DESTEGE YAKLASIYOR (LONG adayi)", (a["price"] - a["sup"]) / a["price"]
    else:
        head, dist = f"{name} DIRENCE YAKLASIYOR (SHORT adayi)", (a["res"] - a["price"]) / a["price"]
    note = ""
    if a["kind"] != "yatay":                           # trend yonu notu
        with_trend = (a["kind"] == "yukselen") == (a["side"] == "LONG")
        note = "\nTrend yonunde" if with_trend else "\nTrende karsi, kirilma riski daha yuksek"
    return (f"{head}\n{kind_text(a)}{note}\nFiyat: {a['price']:.6g} | Seviyeye uzaklik: %{dist * 100:.2f}\n"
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

    for a in found:                                              # erken uyari
        key = f"a|{a['symbol']}|{a['side']}"
        if a["side"] and now - state.get(key, 0) >= ALERT_HOURS * 3600:
            state[key] = now
            tg(alert_text(a))

    new_all = [a for a in found if now - state.get(f"s|{a['symbol']}", 0) >= NEW_GAP_HOURS * 3600]
    new = new_all[:TOP_N]                                        # kanala YENI giren coinler (listede kalanlar tekrar yazilmaz)
    waiting = {a["symbol"] for a in new_all[TOP_N:]}             # mesaja sigmayanlar bir sonraki taramada gelir
    for a in found:
        if a["symbol"] not in waiting:
            state[f"s|{a['symbol']}"] = now                      # "son gorulme" zamani
    if new:
        lines = ["YENI KANAL BULUNDU:"]
        for a in new:
            where = "destege yakin" if a["pos"] <= 30 else "dirence yakin" if a["pos"] >= 70 else "ortada"
            lines.append(f"{a['symbol'].split(':')[0]} | {a['kind']} | {where} (%{a['pos']:.0f}) | "
                         f"destek {a['sup']:.6g} direnc {a['res']:.6g} | kanal %{a['width'] * 100:.1f} | "
                         f"{a['bounces']} gidip gelme")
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
