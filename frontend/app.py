"""First interactive map UI for Bus Journey Optimizer.

Launch from the project root with:
    python -m streamlit run frontend/app.py
"""

from __future__ import annotations

import os
import json
from datetime import datetime
from pathlib import Path
import re
import subprocess
import sys

import folium
import streamlit as st
from folium.plugins import MarkerCluster
from streamlit.components.v1 import html

from backend.repository import DEFAULT_DB_PATH, BusRepository


TAIPEI_CENTER = (25.0478, 121.5319)
MAP_HEIGHT = 720


@st.cache_data(ttl=300, show_spinner="讀取本機站牌資料…")
def load_mapped_stops(database_path: str) -> tuple[list[dict], str]:
    repository = BusRepository(database_path)
    stops = repository.map_stops()
    summary = repository.summary()
    return stops, str(summary["last_synced_at"])


@st.cache_data(ttl=300, show_spinner="載入站名選項…")
def load_station_names(database_path: str) -> list[str]:
    return BusRepository(database_path).stop_names()


def station_search(station_names: list[str], *, label: str, key: str) -> str | None:
    """Inline searchable selector backed by all distinct local stop names."""
    return st.selectbox(
        label,
        options=station_names,
        index=None,
        placeholder="輸入站名搜尋，例如：臺灣科技大學",
        key=key,
        filter_mode="contains",
    )


def run_live_command(origin: str, destination: str) -> tuple[int, str]:
    """Run the existing backend live planner without duplicating its logic."""
    project_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"
    command = [
        sys.executable, "-m", "backend", "live", origin, destination,
        "--alternatives", "50", "--json",
    ]
    try:
        result = subprocess.run(
            command,
            cwd=project_root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "即時規劃逾時。請稍後再試；若 TDX 回覆 HTTP 429，請等待頻率限制解除。"
    except OSError as exc:
        return 1, f"無法啟動後端規劃器：{exc}"

    output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    return result.returncode, output


def parse_live_candidates(output: str) -> tuple[list[str], list[dict]]:
    """Extract compact candidate summaries from the existing live CLI output."""
    marker = "__BUS_OPTIMIZER_JSON__"
    if marker in output:
        payload = json.loads(output.split(marker, 1)[1].strip())
        candidates = []
        for item in payload.get("candidates", []):
            candidates.append({
                "number": item["number"],
                "route_chain": item["route_chain"],
                "transfers": item["transfers"],
                "movement": format_duration(item["movement_seconds"]),
                "arrival": datetime.fromisoformat(item["arrival"].replace("Z", "+00:00")).strftime("%H:%M:%S") if item["arrival"] else None,
                "total": format_duration(item["total_seconds"]) if item["total_seconds"] is not None else None,
                "wait": format_duration(item["wait_seconds"]) if item["wait_seconds"] is not None else None,
                "legs": item["legs"],
                "details": [],
                "path_stop_uids": list(dict.fromkeys(
                    stop["stop_uid"]
                    for leg in item["legs"] for stop in leg.get("path_stops", [])
                    if stop.get("stop_uid")
                )),
            })
        return [f"ETA 覆蓋 {payload['eta_coverage']}/{payload['boarding_point_count']} 個上車站"], candidates
    lines = output.splitlines()
    heading_pattern = re.compile(
        r"^\s*(\d+)\.\s+(.+?)；轉乘\s+(\d+)\s+次；移動估算\s+(.+)$"
    )
    starts = [index for index, line in enumerate(lines) if heading_pattern.match(line)]
    if not starts:
        return [], []

    summary = [line.strip() for line in lines[:starts[0]]
               if line.startswith(("候選 ", "可用 ETA"))]
    candidates = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        block = lines[start:end]
        match = heading_pattern.match(block[0])
        if not match:
            continue
        candidate = {
            "number": int(match.group(1)),
            "route_chain": match.group(2),
            "transfers": int(match.group(3)),
            "movement": match.group(4),
            "arrival": None,
            "total": None,
            "wait": None,
            "legs": [],
            "details": [],
        }
        for line in block[1:]:
            stripped = line.strip()
            arrival = re.search(
                r"預計抵達\s+([^；]+)；總計\s+([^；]+)；候車期望\s+(.+?)[。.]?$",
                stripped,
            )
            if arrival:
                candidate["arrival"] = arrival.group(1)
                candidate["total"] = arrival.group(2)
                candidate["wait"] = arrival.group(3).rstrip("。.")
                continue
            leg = re.match(
                r"^(.+?)\s+(去程|返程)：等\s+(.+?)\s+\[([^\]]+)\]；搭乘約\s+(.+)$",
                stripped,
            )
            if leg:
                candidate["legs"].append({
                    "route": leg.group(1), "direction": leg.group(2),
                    "wait": leg.group(3), "wait_source": leg.group(4),
                    "ride": leg.group(5),
                })
            elif stripped.startswith(("已評分 ", "TDX ETA 是")):
                continue
            elif stripped:
                candidate["details"].append(stripped)
        candidates.append(candidate)
    return summary, candidates


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return ""
    minutes, remaining = divmod(max(0, int(seconds)), 60)
    return f"{minutes} 分 {remaining} 秒" if minutes else f"{remaining} 秒"


def render_candidate_card(candidate: dict) -> None:
    number = candidate["number"]
    selected = st.session_state.get("selected_live_candidate") == number
    with st.container(border=True):
        st.markdown(f"**{candidate['route_chain']}**")
        st.caption(f"轉乘 {candidate['transfers']} 次")
        if candidate["arrival"]:
            st.markdown(f"**{candidate['total']}** · 抵達 **{candidate['arrival']}**")
            st.caption(f"候車期望 {candidate['wait']}")
        else:
            st.markdown(f"**移動估算下限 {candidate['movement']}**")
            st.caption("候車資料不足，無法估計抵達時間")
        for leg in candidate["legs"]:
            if "wait_seconds" not in leg:
                st.caption(f"{leg['route']} {leg['direction']} · 等 {leg['wait']} · 搭 {leg['ride']}")
            else:
                wait = format_duration(leg.get("wait_seconds")) if leg.get("wait_seconds") is not None else "候車未知"
                st.caption(f"{leg['route']} {leg['direction']} · 等 {wait} · 搭 {format_duration(leg['ride_seconds'])}")
        if candidate["details"]:
            with st.expander("轉乘與 ETA 細節"):
                st.text("\n".join(candidate["details"]))
        if st.button("已選擇" if selected else "選擇此方案",
                     key=f"select-live-candidate-{number}",
                     use_container_width=True):
            st.session_state["selected_live_candidate"] = number
            st.session_state["selected_live_path_stop_uids"] = candidate.get("path_stop_uids", [])
            st.rerun()
        if selected:
            st.success("已選取此方案")


def render_live_result(exit_code: int, output: str) -> None:
    summary, candidates = parse_live_candidates(output)
    if not candidates:
        if exit_code != 0:
            st.error("即時規劃沒有完成，後端回報：")
        elif not output:
            st.warning("後端沒有回傳行程結果。")
        if output:
            st.code(output, language=None)
        return

    if summary:
        st.caption(" · ".join(summary))
    if exit_code != 0:
        st.warning("部分方案未能估計完整抵達時間；可展開卡片查看原因。")
    primary = candidates[:3]
    columns = st.columns(3)
    for column, candidate in zip(columns, primary):
        with column:
            render_candidate_card(candidate)

    remaining = candidates[3:]
    if remaining:
        with st.expander(f"其他方案（{len(remaining)}）"):
            for offset in range(0, len(remaining), 3):
                columns = st.columns(3)
                for column, candidate in zip(columns, remaining[offset:offset + 3]):
                    with column:
                        render_candidate_card(candidate)

    selected = st.session_state.get("selected_live_candidate")
    if selected is not None:
        st.info(f"已選擇方案 {selected}；下一步可接上地圖高亮與完整搭乘步驟。")


@st.fragment
def journey_search_panel(station_names: list[str]) -> None:
    st.subheader("搜尋公車站牌")
    st.caption("在起點或終點欄位直接輸入站名，符合的站點會立即篩選出來。")
    with st.form("journey_search", clear_on_submit=False):
        origin_col, destination_col, navigation_col = st.columns([1, 1, 0.7])
        with origin_col:
            origin_stop = station_search(station_names, label="起點站牌", key="origin_stop")
        with destination_col:
            destination_stop = station_search(
                station_names, label="終點站牌", key="destination_stop",
            )
        with navigation_col:
            st.markdown("**導航**")
            navigation_clicked = st.form_submit_button(
                "開始導航",
                type="primary",
                use_container_width=True,
            )

    if navigation_clicked:
        st.session_state.pop("selected_live_candidate", None)
        st.session_state.pop("selected_live_path_stop_uids", None)
        st.session_state.pop("live_output", None)
        st.session_state.pop("live_exit_code", None)
        st.session_state.pop("live_query", None)
        if not origin_stop or not destination_stop:
            st.warning("請先選擇起點與終點站牌。")
        else:
            st.session_state["live_query"] = (origin_stop, destination_stop)
            with st.spinner("正在查詢 TDX 即時 ETA 並計算候選路線…"):
                exit_code, output = run_live_command(origin_stop, destination_stop)
            st.session_state["live_exit_code"] = exit_code
            st.session_state["live_output"] = output

    if st.session_state.get("live_output") is not None:
        st.subheader("即時行程結果")
        query = st.session_state.get("live_query")
        if query:
            st.caption(f"{query[0]} → {query[1]}")
        render_live_result(
            st.session_state.get("live_exit_code", 1),
            st.session_state["live_output"],
        )


def build_stop_map(stops: list[dict], highlighted_stop_uids: set[str] | None = None) -> folium.Map:
    """Build a whole-Taipei OSM map with clustered stop markers."""
    map_view = folium.Map(
        location=TAIPEI_CENTER,
        zoom_start=10,
        min_zoom=8,
        max_zoom=19,
        tiles="OpenStreetMap",
        control_scale=True,
        prefer_canvas=True,
    )
    station_cluster = MarkerCluster(
        name="公車站牌",
        maxClusterRadius=38,
        show=True,
    ).add_to(map_view)
    highlighted_layer = folium.FeatureGroup(name="所選方案經過站牌", show=True)
    highlighted_layer.add_to(map_view)
    folium.map.CustomPane("selectedRouteStops", z_index=720, pointer_events=False).add_to(map_view)
    highlighted_stop_uids = highlighted_stop_uids or set()
    locations = []
    for stop in stops:
        if stop.get("latitude") is None or stop.get("longitude") is None:
            continue
        location = [float(stop["latitude"]), float(stop["longitude"])]
        locations.append(location)
        stop_name = str(stop.get("name_zh") or "公車站牌")
        marker = folium.Marker(location=location, tooltip=stop_name)
        folium.Popup(stop_name, max_width=260).add_to(marker)
        marker.add_to(station_cluster)
        source_uids = set(str(stop.get("source_stop_uids") or stop.get("stop_uid") or "").split(","))
        if source_uids & highlighted_stop_uids:
            folium.CircleMarker(
                location=location,
                pane="selectedRouteStops",
                radius=9,
                color="#ffffff",
                weight=4,
                fill=True,
                fill_color="#ffffff",
                fill_opacity=1,
            ).add_to(highlighted_layer)
            folium.CircleMarker(
                location=location,
                pane="selectedRouteStops",
                radius=5,
                color="#075985",
                weight=2,
                fill=True,
                fill_color="#06b6d4",
                fill_opacity=1,
                tooltip=f"方案經過：{stop_name}",
            ).add_to(highlighted_layer)
    if locations:
        south = min(point[0] for point in locations)
        north = max(point[0] for point in locations)
        west = min(point[1] for point in locations)
        east = max(point[1] for point in locations)
        map_view.fit_bounds([[south, west], [north, east]], padding=(18, 18), max_zoom=11)
    folium.LayerControl(collapsed=True).add_to(map_view)
    return map_view


def main() -> None:
    st.set_page_config(page_title="Bus Journey Optimizer", layout="wide")
    st.title("Bus Journey Optimizer")
    st.caption("臺北市公車站牌地圖｜可拖曳、縮放；站牌以群集標記呈現。")

    database_path = Path(DEFAULT_DB_PATH)
    if not database_path.exists():
        st.warning("找不到本機 SQLite 資料庫。請先在專案資料夾執行 `python -m backend sync`。")
        return

    if st.button("重新載入站牌"):
        load_mapped_stops.clear()
        load_station_names.clear()
        st.rerun()

    with st.spinner("載入台北公車站牌…"):
        stops, last_sync = load_mapped_stops(str(database_path))
    if not stops:
        st.warning("SQLite 中沒有帶座標的站牌；請先同步靜態公車資料。")
        return

    metric_col, sync_col = st.columns([1, 3])
    linked_stop_records = sum(int(stop.get("source_record_count") or 1) for stop in stops)
    metric_col.metric("\u5be6\u969b\u7ad9\u724c\u4f4d\u7f6e", f"{len(stops):,}")
    sync_col.caption(f"靜態資料最後同步（UTC）：{last_sync}")
    st.caption(f"\u5df2\u5c07 {linked_stop_records:,} \u7b46\u8def\u7dda\u7ad9\u724c\u8cc7\u6599\u4f9d\u7ad9\u4f4d\u8207\u5ea7\u6a19\u5408\u4f75\uff1b\u5730\u5716\u7fa4\u96c6\u6578\u4ee3\u8868\u9644\u8fd1\u4e0d\u540c\u7ad9\u4f4d\u6578\u3002")

    station_names = load_station_names(str(database_path))
    journey_search_panel(station_names)
    selected_uids = set(st.session_state.get("selected_live_path_stop_uids", []))
    map_view = build_stop_map(stops, selected_uids)
    html(map_view.get_root().render(), height=MAP_HEIGHT, scrolling=False)
    st.caption("底圖由 OpenStreetMap 提供，需要網路連線；站牌座標取自本機 SQLite。")
    if selected_uids:
        st.caption("紅黃圓圈標示所選方案經過的站牌；目前只高亮站牌，尚未繪製公車路線線形。")


if __name__ == "__main__":
    main()
