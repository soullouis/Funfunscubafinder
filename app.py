import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from flask import Flask, jsonify, request

from scuba_data import PORTS, RISA_STATIONS

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)

PORT_MAP = {str(p["id"]): p for p in PORTS}


def http_get(url, timeout=7):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def post_risa(endpoint, data, timeout=7):
    url = f"https://www.nifs.go.kr/risa/risa/risaA/{endpoint}"
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "User-Agent": "Mozilla/5.0",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://www.nifs.go.kr/risa/risa/risaA/actionRisaInfo.do",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def haversine(lat1, lon1, lat2, lon2):
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def parse_dms_coords(html):
    # e.g. 동경129:11 북위37:26
    m = re.search(r"동경\s*(\d+):(\d+)\s*북위\s*(\d+):(\d+)", html)
    if m:
        lon = int(m.group(1)) + int(m.group(2)) / 60.0
        lat = int(m.group(3)) + int(m.group(4)) / 60.0
        return round(lat, 4), round(lon, 4)
    return None, None


def parse_badatime_main(port_id):
    html = http_get(f"https://www.badatime.com/{port_id}")
    lat, lon = parse_dms_coords(html)

    # Address
    addr = ""
    m_addr = re.search(r"말띠\s*[A-Za-z0-9_\- ]*\s*([가-힣]+(?:특별시|광역시|특별자치시|도|시|군|구)[^<\n]{2,40}?)\s*평균해면", html)
    if m_addr:
        addr = re.sub(r"\s+", " ", m_addr.group(1)).strip()

    # Sunrise / Sunset from s_rs
    sunrise, sunset = "", ""
    m_rs = re.search(r'class=["\']s_rs["\'][^>]*>\s*(\d{2}:\d{2})\s*(\d{2}:\d{2})', html)
    if m_rs:
        sunrise, sunset = m_rs.group(1), m_rs.group(2)

    # Marine weather table (일자 날씨 풍향 풍속 파고)
    marine_days = []
    idx = html.find("(풍속 :")
    if idx == -1:
        idx = html.rfind("바다날씨")
    if idx != -1:
        chunk = html[idx : idx + 6000]
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", chunk, re.S)
        cur_date = ""
        for tr in rows:
            cells = [
                re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
                for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)
            ]
            if not cells or cells[0] == "일자":
                continue
            if len(cells) >= 6 and re.match(r"\d{2}\.\d{2}", cells[0]):
                cur_date = cells[0]
                marine_days.append(
                    {
                        "date": cur_date,
                        "ampm": cells[1],
                        "sky": cells[2],
                        "windDir": cells[3],
                        "windSpeed": cells[4],
                        "wave": cells[5],
                    }
                )
            elif len(cells) >= 5 and cur_date and cells[0] in ("오전", "오후"):
                marine_days.append(
                    {
                        "date": cur_date,
                        "ampm": cells[0],
                        "sky": cells[1],
                        "windDir": cells[2],
                        "windSpeed": cells[3],
                        "wave": cells[4],
                    }
                )

    return {
        "lat": lat,
        "lon": lon,
        "addr": addr,
        "sunrise": sunrise,
        "sunset": sunset,
        "marineDays": marine_days[:10],
    }


def parse_badatime_hour(port_id):
    html = http_get(f"https://www.badatime.com/{port_id}/hour-cast")
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S)
    hourly_cards = []
    for tr in rows:
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
            for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)
        ]
        if cells and any("시" in c and "℃" in c and "파고" in c for c in cells):
            for c in cells:
                m_t = re.search(r"(\d{2})시", c)
                m_temp = re.search(r"(-?\d+)℃", c)
                m_wind = re.search(r"([가-힣]+풍)\s*([\d.]+)m/s", c)
                m_wave = re.search(r"파고\s*([\d.]+)m", c)
                m_hum = re.search(r"습도\s*(\d+)%", c)
                m_rain = re.search(r"강수\s*([\d.]+)mm", c)
                if m_t:
                    hourly_cards.append(
                        {
                            "hour": m_t.group(1) + ":00",
                            "temp": int(m_temp.group(1)) if m_temp else None,
                            "windDir": m_wind.group(1) if m_wind else "",
                            "windSpeed": float(m_wind.group(2)) if m_wind else None,
                            "wave": float(m_wave.group(1)) if m_wave else None,
                            "humidity": int(m_hum.group(1)) if m_hum else None,
                            "rain": float(m_rain.group(1)) if m_rain else 0.0,
                        }
                    )
            break
    return hourly_cards[:12]


def parse_badatime_seatemp(port_id):
    html = http_get(f"https://www.badatime.com/{port_id}/sea-temp")
    main_temp = None
    m_main = re.search(r"(-?\d+\.\d+)\s*℃", html)
    if m_main:
        main_temp = float(m_main.group(1))

    obs_time = ""
    m_obs = re.search(r"관측시간\s*:\s*(\d{4}년\s*\d{2}월\s*\d{2}일\s*\d{2}:\d{2})", html)
    if m_obs:
        obs_time = m_obs.group(1)

    stations = []
    m_tbl = re.search(r'<table[^>]*suon_table[^>]*>(.*?)</table>', html, re.S)
    if m_tbl:
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m_tbl.group(1), re.S):
            cells = [
                re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
                for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)
            ]
            m_st = re.search(r"/sea-temp/([^/\"']+)", tr)
            if len(cells) >= 3 and "℃" in cells[1]:
                m_v = re.search(r"(-?\d+\.\d+)", cells[1])
                stations.append(
                    {
                        "name": cells[0],
                        "temp": float(m_v.group(1)) if m_v else None,
                        "dist": cells[2],
                        "code": m_st.group(1) if m_st else "",
                    }
                )

    # Also fetch last year's same month from the first station on badatime if available
    last_year_badatime = None
    if stations and stations[0].get("code"):
        try:
            now = datetime.now()
            ym_last = f"{now.year - 1}-{now.month:02d}"
            day_str = f"{now.month:02d}월 {now.day:02d}일"
            h_hist = http_get(
                f"https://www.badatime.com/{port_id}/sea-temp/{stations[0]['code']}/{ym_last}",
                timeout=5,
            )
            idx = h_hist.find(day_str)
            if idx != -1:
                row_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h_hist[idx : idx + 250]))
                temps = re.findall(r"(-?\d+\.\d+)\s*℃", row_txt)
                if temps:
                    last_year_badatime = {
                        "station": stations[0]["name"],
                        "date": f"{now.year - 1}-{now.month:02d}-{now.day:02d}",
                        "min": float(temps[0]),
                        "max": float(temps[1]) if len(temps) > 1 else float(temps[0]),
                    }
        except Exception:
            pass

    return {
        "mainTemp": main_temp,
        "obsTime": obs_time,
        "stations": stations[:6],
        "lastYearBadatime": last_year_badatime,
    }


def fetch_open_meteo(lat, lon):
    if lat is None or lon is None:
        return {}
    w_url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&hourly=temperature_2m,weather_code,wind_speed_10m,wind_direction_10m,wind_gusts_10m,precipitation_probability"
        "&daily=sunrise,sunset&wind_speed_unit=ms&timezone=Asia/Seoul&forecast_days=10"
    )
    m_url = (
        f"https://marine-api.open-meteo.com/v1/marine?latitude={lat}&longitude={lon}"
        "&hourly=wave_height,wave_direction,wave_period&timezone=Asia/Seoul&forecast_days=10"
    )
    w_data = json.loads(http_get(w_url, timeout=7))
    m_data = {}
    try:
        m_data = json.loads(http_get(m_url, timeout=7))
    except Exception:
        m_data = {}

    wh = w_data.get("hourly", {})
    mh = m_data.get("hourly", {})
    times = wh.get("time", [])
    m_times = mh.get("time", [])
    m_idx = {t: i for i, t in enumerate(m_times)}

    now_str = datetime.now().strftime("%Y-%m-%dT%H:00")
    start_i = 0
    for i, t in enumerate(times):
        if t >= now_str:
            start_i = i
            break

    hourly = []
    for i in range(start_i, min(start_i + 24, len(times))):
        t = times[i]
        mi = m_idx.get(t)
        hourly.append(
            {
                "time": t,
                "hour": t[11:16],
                "date": t[:10],
                "temp": wh.get("temperature_2m", [None])[i],
                "weatherCode": wh.get("weather_code", [0])[i],
                "windSpeed": wh.get("wind_speed_10m", [None])[i],
                "windGusts": wh.get("wind_gusts_10m", [None])[i],
                "windDirDeg": wh.get("wind_direction_10m", [None])[i],
                "rainProb": wh.get("precipitation_probability", [0])[i],
                "waveHeight": mh.get("wave_height", [None])[mi] if mi is not None else None,
                "wavePeriod": mh.get("wave_period", [None])[mi] if mi is not None else None,
                "waveDirDeg": mh.get("wave_direction", [None])[mi] if mi is not None else None,
            }
        )

    by_date = {}
    for i, t in enumerate(times):
        d_str = t[:10]
        hh = t[11:16]
        mi = m_idx.get(t)
        rec = {
            "hour": hh,
            "temp": wh.get("temperature_2m", [None])[i],
            "weatherCode": wh.get("weather_code", [0])[i],
            "windSpeed": wh.get("wind_speed_10m", [None])[i],
            "windGusts": wh.get("wind_gusts_10m", [None])[i],
            "windDirDeg": wh.get("wind_direction_10m", [None])[i],
            "rainProb": wh.get("precipitation_probability", [0])[i],
            "waveHeight": mh.get("wave_height", [None])[mi] if mi is not None else None,
            "wavePeriod": mh.get("wave_period", [None])[mi] if mi is not None else None,
            "waveDirDeg": mh.get("wave_direction", [None])[mi] if mi is not None else None,
        }
        by_date.setdefault(d_str, []).append(rec)

    daily_list = []
    for d_str in sorted(by_date.keys()):
        recs = by_date[d_str]
        temps = [r["temp"] for r in recs if r["temp"] is not None]
        winds = [r["windSpeed"] for r in recs if r["windSpeed"] is not None]
        gusts = [r["windGusts"] for r in recs if r["windGusts"] is not None]
        rains = [r["rainProb"] for r in recs if r["rainProb"] is not None]
        waves = [r["waveHeight"] for r in recs if r["waveHeight"] is not None]
        mid = next((r for r in recs if r["hour"] == "12:00"), recs[len(recs) // 2])
        peak_wind = max(recs, key=lambda r: r["windSpeed"] if r["windSpeed"] is not None else -1)
        peak_wave = max(recs, key=lambda r: r["waveHeight"] if r["waveHeight"] is not None else -1)
        slots = [r for r in recs if r["hour"] in ("06:00", "09:00", "12:00", "15:00", "18:00")]
        daily_list.append({
            "date": d_str,
            "tempMin": round(min(temps), 1) if temps else None,
            "tempMax": round(max(temps), 1) if temps else None,
            "weatherCode": mid.get("weatherCode", 0),
            "rainProbMax": max(rains) if rains else 0,
            "windSpeedMax": round(max(winds), 1) if winds else None,
            "windGustsMax": round(max(gusts), 1) if gusts else None,
            "windDirDeg": peak_wind.get("windDirDeg"),
            "waveHeightMax": round(max(waves), 2) if waves else None,
            "wavePeriod": peak_wave.get("wavePeriod"),
            "waveDirDeg": peak_wave.get("waveDirDeg"),
            "slots": slots,
        })

    daily = w_data.get("daily", {})
    sunrise = daily.get("sunrise", [""])[0][11:16] if daily.get("sunrise") else ""
    sunset = daily.get("sunset", [""])[0][11:16] if daily.get("sunset") else ""

    return {"hourly": hourly, "daily": daily_list, "sunrise": sunrise, "sunset": sunset}


def fetch_nifs_depth(lat, lon):
    if lat is None or lon is None or not RISA_STATIONS:
        return None
    best = min(RISA_STATIONS, key=lambda s: haversine(lat, lon, s["lat"], s["lon"]))
    dist_km = round(haversine(lat, lon, best["lat"], best["lon"]), 1)
    today = datetime.now().strftime("%Y-%m-%d")
    last_year = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")

    cur_row = None
    ly_row = None
    try:
        res = post_risa(
            "searchRisaInfoList.do",
            {"obsrvnGroupNm": "", "obsvtrCd": best["obsvtrCd"], "obsFrom": today, "obsTo": today},
        )
        rows = res.get("retList", [])
        if rows:
            cur_row = rows[-1]
    except Exception:
        pass

    try:
        res_ly = post_risa(
            "searchRisaInfoList.do",
            {"obsrvnGroupNm": "", "obsvtrCd": best["obsvtrCd"], "obsFrom": last_year, "obsTo": last_year},
        )
        rows_ly = res_ly.get("retList", [])
        if rows_ly:
            ly_row = rows_ly[len(rows_ly) // 2]
    except Exception:
        pass

    if not cur_row and not ly_row:
        return None

    def pack(r):
        if not r:
            return None
        return {
            "dt": r.get("obsrvnDt", ""),
            "surface": {"temp": r.get("wtrTempS"), "depth": r.get("sfclyrDpwt")},
            "mid": {"temp": r.get("wtrTempM"), "depth": r.get("mlyrDpwt")},
            "bottom": {"temp": r.get("wtrTempB"), "depth": r.get("btmlyrDpwt")},
        }

    return {
        "stationName": best.get("obsvtrKornNm", ""),
        "stationCode": best.get("obsvtrCd", ""),
        "distKm": dist_km,
        "current": pack(cur_row),
        "lastYear": pack(ly_row),
        "lastYearDate": last_year,
    }


def build_port_payload(port_id, force=False):
    port_id = str(port_id)
    if port_id not in PORT_MAP:
        port_id = "197"
    port_info = PORT_MAP[port_id]
    cache_path = os.path.join(DATA_DIR, f"cache_{port_id}.json")

    if not force and os.path.exists(cache_path):
        try:
            age = time.time() - os.path.getmtime(cache_path)
            if age < 600:
                with open(cache_path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if "windyDaily" in cached:
                    return cached
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=3) as ex:
        f_main = ex.submit(parse_badatime_main, port_id)
        f_hour = ex.submit(parse_badatime_hour, port_id)
        f_temp = ex.submit(parse_badatime_seatemp, port_id)
        main_data = f_main.result()
        hour_data = f_hour.result()
        temp_data = f_temp.result()

    lat, lon = main_data.get("lat"), main_data.get("lon")
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_om = ex.submit(fetch_open_meteo, lat, lon)
        f_nifs = ex.submit(fetch_nifs_depth, lat, lon)
        om_data = f_om.result()
        nifs_data = f_nifs.result()

    sunrise = main_data.get("sunrise") or om_data.get("sunrise") or ""
    sunset = main_data.get("sunset") or om_data.get("sunset") or ""

    payload = {
        "port": port_info,
        "addr": main_data.get("addr", ""),
        "lat": lat,
        "lon": lon,
        "sunrise": sunrise,
        "sunset": sunset,
        "marineDays": main_data.get("marineDays", []),
        "badatimeHourly": hour_data,
        "seaTemp": temp_data,
        "windyHourly": om_data.get("hourly", []),
        "windyDaily": om_data.get("daily", []),
        "nifs": nifs_data,
    }

    try:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception:
        pass
    return payload


@app.get("/api/load")
def load():
    port_id = "197"
    state_file = os.environ.get("STATE_FILE")
    if state_file and os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                st = json.load(f)
            saved_id = st.get("scuba.selectedPort")
            if saved_id and str(saved_id) in PORT_MAP:
                port_id = str(saved_id)
        except Exception:
            pass
    return jsonify(build_port_payload(port_id, force=False))


@app.get("/api/port")
def get_port():
    port_id = request.args.get("id", "197")
    force = request.args.get("refresh") == "1"
    return jsonify(build_port_payload(port_id, force=force))
