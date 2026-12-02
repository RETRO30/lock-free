"""Build an offline interactive HTML report from a measure-memory.ps1 run."""

import argparse
import csv
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile


MB = 1_000_000
KB = 1000
WRITES = {"pushes": ("push", "#245d9a"), "pops": ("pop", "#ba4b27")}
READS = dict(zip(
    (f"reader_{number}_reads" for number in range(1, 5)),
    zip(
        (f"Читатель {number}" for number in range(1, 5)),
        ("#00816d", "#7751a3", "#9d630c", "#aa3e73"),
    ),
))
STACK_FIELDS = (
    "active_nodes", "retired_states", "retired_nodes", "object_bytes",
    "peak_retired_states", "peak_retired_nodes", "peak_object_bytes",
)


def read_samples(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        integer_fields = ("elapsed_ms", *fields)
        missing = set((*integer_fields, "phase")) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path.name}: отсутствуют столбцы {', '.join(sorted(missing))}")
        samples = []
        for row in reader:
            try:
                sample = {name: int(row[name]) for name in integer_fields}
            except (TypeError, ValueError):
                raise ValueError(f"{path.name}, строка {reader.line_num}: ожидались целые числа") from None
            if any(sample[name] < 0 for name in fields):
                raise ValueError(f"{path.name}, строка {reader.line_num}: отрицательное значение счётчика")
            if samples and sample["elapsed_ms"] < samples[-1]["elapsed_ms"]:
                raise ValueError(f"{path.name}, строка {reader.line_num}: время идёт назад")
            samples.append({**sample, "phase": row["phase"]})
        if not samples:
            raise ValueError(f"{path.name}: нет измерений")
    return samples


def curve(samples, field, label, color, divisor=1, dash=False, step=False):
    return {
        "label": label, "color": color, "dash": dash, "step": step,
        "points": [(row["elapsed_ms"] / 1000, row[field] / divisor) for row in samples],
    }


def rate(samples, field, label, color):
    points = []
    for previous, current in zip(samples, samples[1:]):
        dt = current["elapsed_ms"] - previous["elapsed_ms"]
        if dt > 0:
            time = (current["elapsed_ms"] + previous["elapsed_ms"]) / 2000
            points.append((time, 1000 * (current[field] - previous[field]) / dt))
    return {"label": label, "color": color, "points": points}


def report_data(folder):
    memory = read_samples(folder / "memory.csv", ("working_set_bytes", "private_bytes"))
    stack = read_samples(folder / "stack.csv", (*WRITES, *READS, *STACK_FIELDS))
    summary_path = folder / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8-sig")) if summary_path.exists() else {}
    if not isinstance(summary, dict):
        raise ValueError("summary.json: ожидался объект")
    peak = summary.get("peak_working_set_bytes")
    if peak is not None and (type(peak) is not int or peak <= 0):
        raise ValueError("summary.json: некорректный системный пик рабочего набора")

    load_end = next((row["elapsed_ms"] / 1000 for row in stack if row["phase"] == "load_end"), None)
    load_memory = [row for row in memory if row["phase"] == "load"]
    start = min(0, memory[0]["elapsed_ms"] / 1000, stack[0]["elapsed_ms"] / 1000)
    stop = max(memory[-1]["elapsed_ms"], stack[-1]["elapsed_ms"]) / 1000
    charts = [
        {"title": "Память процесса", "unit": "МБ", "curves": [
            curve(memory, "working_set_bytes", "Рабочий набор", "#245d9a", MB),
            curve(memory, "private_bytes", "Private Bytes", "#00816d", MB),
        ]},
        {"title": "Память объектов стека", "unit": "КБ", "curves": [
            curve(stack, "object_bytes", "Объём объектов", "#245d9a", KB),
            curve(stack, "peak_object_bytes", "Максимум с начала", "#ba4b27", KB, dash=True, step=True),
        ]},
        {"title": "Узлы и отложенные версии", "unit": "объекты", "log": True, "curves": [
            curve(stack, "active_nodes", "Активные узлы", "#7751a3"),
            curve(stack, "retired_states", "Версии в очереди", "#245d9a"),
            curve(stack, "retired_nodes", "Снятые узлы", "#00816d"),
            curve(stack, "peak_retired_states", "Пик версий", "#ba4b27", dash=True, step=True),
            curve(stack, "peak_retired_nodes", "Пик снятых узлов", "#aa3e73", dash=True, step=True),
        ]},
        {"title": "Скорость операций по потокам", "unit": "операций/с", "curves": [
            rate(stack, field, *series) for field, series in (WRITES | READS).items()
        ]},
    ]
    if peak is not None:
        charts[0]["curves"].append({
            "label": "Системный пик рабочего набора", "color": "#ba4b27", "dash": True, "reference": True,
            "points": [(start, peak / MB), (stop, peak / MB)],
        })

    log_path = folder / "stdout.log"
    log = log_path.read_text(encoding="utf-8-sig") if log_path.exists() else ""
    log_readers = {
        int(number): (int(checked), int(errors))
        for number, checked, errors in re.findall(
            r"^Reader (\d+): \d+ reads, (\d+) checked versions, (\d+) errors$", log, re.MULTILINE
        )
    }
    last = stack[-1]
    return {
        "name": folder.name, "charts": charts, "domain": [start, max(start + .001, stop)],
        "loadEnd": load_end, "peak": None if peak is None else peak / MB,
        "maxPrivate": max(row["private_bytes"] for row in load_memory) / MB if load_memory else None,
        "operations": last["pushes"] + last["pops"],
        "writers": [last[field] for field in WRITES],
        "readers": [
            [READS[field][0], last[field], *log_readers.get(number, (None, None))]
            for number, field in enumerate(READS, 1)
        ],
    }


def main():
    parser = argparse.ArgumentParser(description="Построить интерактивный profile.html из папки прогона.")
    parser.add_argument("folder", type=Path, help="Папка с memory.csv и stack.csv")
    args = parser.parse_args()
    output = args.folder / "profile.html"
    temporary = None
    try:
        # A folder name can contain characters that interact with the HTML parser.
        data = json.dumps(report_data(args.folder.resolve()), ensure_ascii=False).replace("<", "\\u003c")
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(PAGE.replace("<!-- RUN DATA -->", data))
        temporary.replace(output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Ошибка: {error}\n")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print(output.resolve())


PAGE = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Профиль стресс-теста</title>
<style>
    :root { color-scheme: light; font-family: system-ui, sans-serif; color: #152938; background: #edf2f4; }
    * { box-sizing: border-box; }
    body { margin: 0; }
    main { max-width: 1160px; margin: auto; padding: 38px clamp(14px, 4vw, 48px) 48px; }
    h1 { font-size: clamp(26px, 5vw, 40px); margin: 0 0 5px; letter-spacing: -.03em; }
    h2 { font-size: 19px; margin: 0 0 8px; }
    p { margin: 0; }
    #name, #range, .label, .hint { color: #496376; }
    #name { overflow-wrap: anywhere; }
    #summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin: 24px 0; }
    .stat, section { background: white; border: 1px solid #d5e0e6; border-radius: 12px; }
    .stat { padding: 13px 15px; }
    .label, .hint, #range { font-size: 13px; }
    .stat strong { display: block; margin-top: 5px; font-size: 21px; font-variant-numeric: tabular-nums; }
    #toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; margin-bottom: 12px; }
    #range { margin-inline-end: auto; }
    button { font: inherit; color: inherit; cursor: pointer; }
    #reset { padding: 5px 10px; background: white; border: 1px solid #bbcdd7; border-radius: 6px; }
    section { padding: 14px 14px 7px; margin-top: 12px; }
    .legend { display: flex; flex-wrap: wrap; gap: 2px 9px; }
    .legend button { font-size: 13px; padding: 3px 4px; background: none; border: 0; border-radius: 4px; }
    .legend button:hover, .legend button:focus-visible { background: #eaf1f5; }
    .legend button[aria-pressed=false] { opacity: .6; text-decoration: line-through; }
    .swatch { display: inline-block; vertical-align: middle; width: 16px; margin-right: 5px; border-top: 2px solid; }
    canvas { width: 100%; height: 190px; display: block; cursor: crosshair; touch-action: pan-y; }
    #tip { position: fixed; z-index: 1; pointer-events: none; padding: 8px 12px; border: 1px solid #bacbd5;
           border-radius: 7px; background: #fff; box-shadow: 0 3px 15px #15293822; font-size: 12px; }
    #tip p { margin: 3px 0; }
    #totals { padding-bottom: 12px; }
    .table { overflow-x: auto; }
    table { border-collapse: collapse; width: 100%; font-size: 14px; font-variant-numeric: tabular-nums; }
    th, td { padding: 8px 5px; border-bottom: 1px solid #e1e9ee; text-align: right; white-space: nowrap; }
    th:first-child, td:first-child { text-align: left; }
</style>
</head>
<body>
<main>
    <h1>Профиль стресс-теста</h1>
    <p id="name"></p>
    <div id="summary"></div>
    <div id="toolbar">
        <p class="hint">Наведите курсор для просмотра значений. Выделите интервал перетаскиванием для увеличения.</p>
        <output id="range"></output>
        <button id="reset" type="button">Сбросить масштаб</button>
    </div>
    <div id="charts"></div>
    <section id="totals">
        <h2>Итоги по потокам</h2>
        <p id="writes" class="hint"></p>
        <div class="table"><table>
            <thead><tr><th>Поток</th><th>Захваты снимка</th><th>Проверено версий</th><th>Ошибки</th></tr></thead>
            <tbody id="readers"></tbody>
        </table></div>
    </section>
</main>
<div id="tip" hidden></div>
<script id="run-data" type="application/json"><!-- RUN DATA --></script>
<script>
"use strict";
const run = JSON.parse(document.querySelector("#run-data").textContent);
const get = id => document.getElementById(id);
const format = new Intl.NumberFormat("ru", { maximumFractionDigits: 3 });
const display = (number, unit = "") => number == null ? "—" : format.format(number) + (unit ? " " + unit : "");
const element = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
};

get("name").textContent = run.name;
for (const [label, value, unit] of [
    ["Длительность нагрузки", run.loadEnd, "с"],
    ["Пик рабочего набора", run.peak, "МБ"],
    ["Максимум Private Bytes по отсчётам", run.maxPrivate, "МБ"],
    ["Операции писателя", run.operations, ""],
]) {
    const stat = element("div", "", "stat");
    stat.append(element("p", label, "label"), element("strong", display(value, unit)));
    get("summary").append(stat);
}
get("writes").textContent = "Писатель · " + display(run.writers[0]) + " push · " + display(run.writers[1]) + " pop";
for (const [name, ...values] of run.readers) {
    const row = element("tr");
    row.append(element("td", name), ...values.map(value => element("td", display(value))));
    get("readers").append(row);
}

let view = [...run.domain];
let cursor = null;
let drag = null;
const charts = [];
const tip = get("tip");
const margins = { left: 67, right: 15, top: 24, bottom: 25 };

function bounds(canvas) {
    return { left: margins.left, top: margins.top, right: canvas.clientWidth - margins.right,
             bottom: canvas.clientHeight - margins.bottom };
}

function tickStep(span, count) {
    const rough = span / count;
    const base = 10 ** Math.floor(Math.log10(rough));
    return [1, 2, 5, 10].find(factor => base * factor >= rough) * base;
}

function line(ctx, x1, y1, x2, y2, color) {
    ctx.strokeStyle = color;
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.stroke();
}

function draw(chart) {
    const { canvas, curves } = chart;
    const width = canvas.clientWidth, height = canvas.clientHeight, ratio = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
        canvas.width = Math.round(width * ratio);
        canvas.height = Math.round(height * ratio);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    const { left, right, top, bottom } = bounds(canvas);
    const x = time => left + (time - view[0]) * (right - left) / (view[1] - view[0]);
    const visible = curves.filter(series => !series.hidden);
    const transform = chart.log ? value => Math.log10(1 + value) : value => value;
    let maximum = 0;
    for (const series of visible) {
        for (const [time, value] of series.points) {
            if ((time >= view[0] && time <= view[1]) || series.points.length === 2) {
                maximum = Math.max(maximum, value);
            }
        }
        // Include neighboring samples so the line stays visible between measured points.
        for (const time of view) {
            const point = nearest(series.points, time);
            if (point) maximum = Math.max(maximum, point[1]);
        }
    }
    const yStep = tickStep(maximum || 1, 4);
    const topValue = chart.log ? Math.max(1, maximum * 1.22) : Math.max(yStep, Math.ceil(maximum / yStep) * yStep);
    const y = value => bottom - transform(value) * (bottom - top) / transform(topValue);
    const yTicks = chart.log ? [0, ...Array.from({ length: 1 + Math.floor(Math.log10(topValue)) }, (_, i) => 10 ** i)]
                             : Array.from({ length: 1 + Math.round(topValue / yStep) }, (_, i) => i * yStep);
    ctx.font = "11px system-ui, sans-serif";
    ctx.fillStyle = "#496376";
    for (const value of yTicks) {
        line(ctx, left, y(value), right, y(value), "#e0e8ed");
        ctx.textAlign = "right";
        ctx.fillText(display(value), left - 6, y(value) + 4);
    }
    const xStep = Math.max(.001, tickStep(view[1] - view[0], Math.max(3, Math.floor((right - left) / 77))));
    const firstTick = Math.ceil(view[0] / xStep) || 0;
    const lastTick = Math.floor(view[1] / xStep + 1e-10);
    ctx.textAlign = "center";
    for (let tick = firstTick; tick <= lastTick; tick++) {
        const time = tick * xStep;
        line(ctx, x(time), top, x(time), bottom, "#e0e8ed");
        ctx.fillText(display(time), x(time), bottom + 16);
    }
    ctx.textAlign = "left";
    ctx.fillText(chart.unit + (chart.log ? " · лог. шкала" : ""), left, 13);
    ctx.textAlign = "right";
    ctx.fillText("Время, с", right, 13);
    line(ctx, left, bottom, right, bottom, "#9ab0be");

    ctx.save();
    ctx.beginPath();
    ctx.rect(left, top, right - left, bottom - top);
    ctx.clip();
    for (const boundary of [0, run.loadEnd]) {
        if (boundary != null) line(ctx, x(boundary), top, x(boundary), bottom, "#b0c1cc");
    }
    for (const series of visible) {
        if (!series.points.length) continue;
        const [startTime, startValue] = series.points[0];
        ctx.strokeStyle = series.color;
        ctx.fillStyle = series.color;
        ctx.lineWidth = 1.7;
        ctx.setLineDash(series.dash ? [5, 3] : []);
        ctx.beginPath();
        let lastValue = startValue;
        ctx.moveTo(x(startTime), y(startValue));
        for (const [time, value] of series.points.slice(1)) {
            if (series.step) ctx.lineTo(x(time), y(lastValue));
            ctx.lineTo(x(time), y(value));
            lastValue = value;
        }
        ctx.stroke();
        if (series.points.length === 1) {
            ctx.fillRect(x(startTime) - 2, y(startValue) - 2, 4, 4);
        }
    }
    ctx.lineWidth = 1;
    ctx.setLineDash([]);
    if (drag) {
        ctx.fillStyle = "#245d9a22";
        ctx.fillRect(x(Math.min(drag.start, drag.end)), top, Math.abs(x(drag.end) - x(drag.start)), bottom - top);
    }
    if (cursor != null) line(ctx, x(cursor), top, x(cursor), bottom, "#688497");
    ctx.restore();
}

function nearest(points, time) {
    let low = 0, high = points.length;
    while (low < high) {
        const middle = Math.floor((low + high) / 2);
        if (points[middle][0] <= time) low = middle + 1;
        else high = middle;
    }
    const before = points[low - 1], after = points[low];
    if (!before) return after;
    if (!after) return before;
    return time - before[0] <= after[0] - time ? before : after;
}

let frame = 0;
function redraw() {
    if (!frame) frame = requestAnimationFrame(() => { frame = 0; charts.forEach(draw); });
}

function setView(interval) {
    view = interval;
    cursor = null;
    tip.hidden = true;
    get("range").textContent = display(view[0]) + " … " + display(view[1], "с");
    redraw();
}

function pointerTime(event, canvas) {
    const { left, right } = bounds(canvas);
    const x = event.clientX - canvas.getBoundingClientRect().left;
    return view[0] + Math.max(0, Math.min(1, (x - left) / (right - left))) * (view[1] - view[0]);
}

for (const chart of run.charts) {
    const card = element("section");
    const legend = element("div", "", "legend");
    const canvas = element("canvas");
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", chart.title);
    for (const series of chart.curves) {
        const button = element("button");
        button.type = "button";
        button.setAttribute("aria-pressed", "true");
        const swatch = element("span", "", "swatch");
        swatch.style.borderColor = series.color;
        if (series.dash) swatch.style.borderTopStyle = "dashed";
        button.append(swatch, series.label);
        button.onclick = () => {
            series.hidden = !series.hidden;
            button.setAttribute("aria-pressed", String(!series.hidden));
            redraw();
        };
        legend.append(button);
    }
    card.append(element("h2", chart.title), legend, canvas);
    get("charts").append(card);
    chart.canvas = canvas;
    charts.push(chart);

    canvas.onpointermove = event => {
        cursor = pointerTime(event, canvas);
        if (drag) {
            drag.end = cursor;
            tip.hidden = true;
        } else {
            tip.replaceChildren(element("strong", display(cursor, "с")));
            for (const series of chart.curves.filter(series => !series.hidden)) {
                const point = nearest(series.points, cursor);
                if (!point) continue;
                const time = series.reference ? "" : " (" + display(point[0], "с") + ")";
                tip.append(element("p", series.label + " · " + display(point[1], chart.unit) + time));
            }
            tip.hidden = false;
            tip.style.left = Math.max(4, Math.min(event.clientX + 14, innerWidth - tip.offsetWidth - 8)) + "px";
            tip.style.top = Math.max(4, Math.min(event.clientY + 14, innerHeight - tip.offsetHeight - 8)) + "px";
        }
        redraw();
    };
    canvas.onpointerdown = event => {
        if (event.button !== 0 || drag) return;
        canvas.setPointerCapture(event.pointerId);
        const time = pointerTime(event, canvas);
        drag = { start: time, end: time };
        tip.hidden = true;
    };
    canvas.onpointerup = event => {
        if (!drag) return;
        const end = pointerTime(event, canvas);
        const start = drag.start;
        drag = null;
        if (Math.abs(end - start) >= Math.max(.001, (view[1] - view[0]) * .01)) {
            setView([Math.min(start, end), Math.max(start, end)]);
        } else {
            redraw();
        }
    };
    canvas.onpointercancel = () => { drag = null; cursor = null; tip.hidden = true; redraw(); };
    canvas.onpointerleave = () => {
        if (!drag) { cursor = null; tip.hidden = true; redraw(); }
    };
}
get("reset").onclick = () => setView([...run.domain]);
new ResizeObserver(redraw).observe(get("charts"));
setView(view);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
