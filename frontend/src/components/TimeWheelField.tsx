import { Check, Clock3, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";

const ROW_HEIGHT = 36;
const MAX_MINUTE = 23 * 60 + 59;

function parseTime(value: string) {
  const [hour = "00", minute = "00"] = value.split(":");
  return Number(hour) * 60 + Number(minute);
}
function formatTime(minutes: number) {
  return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

// Keep several copies on either side of the active row. Rebase by whole
// rotations near the ends so the same values remain under the viewport.
const CYCLES = 9;
const MIDDLE_CYCLE = Math.floor(CYCLES / 2);

function Wheel({ label, values, selected, onSelect, disabledValues = [] }: { label: string; values: number[]; selected: number; onSelect: (value: number) => void; disabledValues?: number[] }) {
  const scroller = useRef<HTMLDivElement>(null);
  const lastSelection = useRef(selected);
  const lastTop = useRef(0);
  const mouseDrag = useRef<{ y: number; top: number; moved: boolean } | null>(null);
  const settleTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const valuesKey = values.join(",");
  const disabled = new Set(disabledValues);
  const count = values.length;
  const [activeIndex, setActiveIndex] = useState(MIDDLE_CYCLE * count + Math.max(0, values.indexOf(selected)));
  const rows = Array.from({ length: count * CYCLES }, (_, index) => values[index % count]);

  function position(top: number) {
    const element = scroller.current;
    if (!element) return;
    element.scrollTop = top;
    lastTop.current = top;
  }

  function centerIndex(value: number) {
    return MIDDLE_CYCLE * count + Math.max(0, values.indexOf(value));
  }

  useLayoutEffect(() => {
    clearTimeout(settleTimer.current);
    position(centerIndex(selected) * ROW_HEIGHT);
    setActiveIndex(centerIndex(selected));
    lastSelection.current = selected;
    // Reset only when the available range changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [valuesKey]);

  useLayoutEffect(() => {
    if (selected !== lastSelection.current) {
      clearTimeout(settleTimer.current);
      position(centerIndex(selected) * ROW_HEIGHT);
      setActiveIndex(centerIndex(selected));
      lastSelection.current = selected;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected, valuesKey]);
  useEffect(() => () => clearTimeout(settleTimer.current), []);

  const wrap = (index: number) => ((index % count) + count) % count;
  function enabledIndex(index: number, direction: number) {
    for (let offset = 0; offset < count; offset++) {
      const candidate = index + offset * direction;
      if (!disabled.has(values[wrap(candidate)])) return candidate;
    }
    return undefined;
  }

  function selectIndex(index: number) {
    const value = values[wrap(index)];
    if (disabled.has(value)) return;
    clearTimeout(settleTimer.current);
    lastSelection.current = value;
    if (index < count * 2 || index >= count * (CYCLES - 2)) {
      index = centerIndex(value);
    }
    setActiveIndex(index);
    position(index * ROW_HEIGHT);
    onSelect(value);
  }

  function step(amount: number) {
    const index = Math.round((scroller.current?.scrollTop ?? 0) / ROW_HEIGHT);
    const next = enabledIndex(index + amount, amount < 0 ? -1 : 1);
    if (next !== undefined) selectIndex(next);
  }

  useEffect(() => {
    const element = scroller.current?.parentElement;
    const handleWheel = (event: WheelEvent) => {
      event.preventDefault();
      if (event.deltaY !== 0) step(event.deltaY > 0 ? 1 : -1);
    };
    element?.addEventListener("wheel", handleWheel, { passive: false });
    return () => element?.removeEventListener("wheel", handleWheel);
  });

  function handleScroll() {
    const element = scroller.current;
    if (!element || !count) return;
    let top = element.scrollTop;
    const direction = top < lastTop.current ? -1 : 1;
    let index = Math.round(top / ROW_HEIGHT);
    // Rebase by an exact number of rotations before reaching a physical edge.
    // The drag origin must move with the scroll position.
    if (index < count * 2 || index >= count * (CYCLES - 2)) {
      const shift = (MIDDLE_CYCLE - Math.floor(index / count)) * count * ROW_HEIGHT;
      const snap = element.style.scrollSnapType;
      element.style.scrollSnapType = "none";
      element.scrollTop = top + shift;
      top = element.scrollTop;
      element.style.scrollSnapType = snap;
      if (mouseDrag.current) mouseDrag.current.top += shift;
      index = Math.round(top / ROW_HEIGHT);
    }
    lastTop.current = top;
    const next = enabledIndex(index, direction);
    if (next !== undefined) {
      setActiveIndex(next);
      const value = values[wrap(next)];
      if (value !== lastSelection.current) {
        lastSelection.current = value;
        onSelect(value);
      }
    }
    clearTimeout(settleTimer.current);
    settleTimer.current = setTimeout(() => {
      if (next !== undefined && Math.abs(element.scrollTop - next * ROW_HEIGHT) > 1) {
        position(next * ROW_HEIGHT);
      }
    }, 160);
  }

  function selectBoundary(index: number, direction: number) {
    const current = Math.round((scroller.current?.scrollTop ?? 0) / ROW_HEIGHT);
    const base = Math.floor(current / count) * count;
    const next = enabledIndex(base + index, direction);
    if (next !== undefined) selectIndex(next);
  }

  return <div className="time-wheel-column">
    <span className="time-wheel-label">{label}</span>
    <div className="time-wheel" role="spinbutton" aria-label={label} aria-valuenow={selected} aria-valuemin={values[0]} aria-valuemax={values.at(-1)} tabIndex={0}
      onKeyDown={(event) => {
        if (event.key === "ArrowUp" || event.key === "ArrowRight") { event.preventDefault(); step(1); }
        else if (event.key === "ArrowDown" || event.key === "ArrowLeft") { event.preventDefault(); step(-1); }
        else if (event.key === "Home") { event.preventDefault(); selectBoundary(0, 1); }
        else if (event.key === "End") { event.preventDefault(); selectBoundary(count - 1, -1); }
      }}>
      <div className="time-wheel-fade" />
      <div className="time-wheel-scroll" ref={scroller} onScroll={handleScroll}
        onPointerDown={(event) => {
          if (event.pointerType !== "mouse" || event.button !== 0) return;
          clearTimeout(settleTimer.current);
          mouseDrag.current = { y: event.clientY, top: event.currentTarget.scrollTop, moved: false };
        }}
        onPointerMove={(event) => {
          const drag = mouseDrag.current;
          if (!drag || event.pointerType !== "mouse" || !(event.buttons & 1)) return;
          const distance = drag.y - event.clientY;
          if (Math.abs(distance) > 4) {
            drag.moved = true;
            event.currentTarget.style.scrollSnapType = "none";
            event.currentTarget.setPointerCapture(event.pointerId);
            event.currentTarget.scrollTop = drag.top + distance;
          }
        }}
        onPointerUp={(event) => {
          if (event.pointerType !== "mouse") return;
          if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
          event.currentTarget.style.scrollSnapType = "";
          if (mouseDrag.current?.moved) handleScroll();
        }}
        onPointerCancel={(event) => { mouseDrag.current = null; event.currentTarget.style.scrollSnapType = ""; }}
        onClickCapture={(event) => {
          if (mouseDrag.current?.moved) { event.preventDefault(); event.stopPropagation(); }
          mouseDrag.current = null;
        }}>
        {rows.map((value, index) => <button type="button" tabIndex={-1} aria-hidden="true" disabled={disabled.has(value)} key={index} className={`time-wheel-option ${index === activeIndex ? "selected" : ""} ${disabled.has(value) ? "disabled" : ""}`} onClick={() => selectIndex(index)}>{String(value).padStart(2, "0")}</button>)}
      </div>
    </div>
  </div>;
}

export function TimeWheelField({ label, value, onChange, min = 0, max = MAX_MINUTE, blockedIntervals = [], seconds = false }: { label: string; value: string; onChange: (value: string) => void; min?: number; max?: number; blockedIntervals?: { startMinute: number; endMinute: number }[]; seconds?: boolean }) {
  const boundedMin = Math.max(0, Math.min(MAX_MINUTE, min));
  const boundedMax = Math.max(boundedMin, Math.min(MAX_MINUTE, max));
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(parseTime(value));
  const [draftSecond, setDraftSecond] = useState(Number(value.split(":")[2] ?? "0"));
  const safeValue = Math.max(boundedMin, Math.min(boundedMax, parseTime(value)));
  const selected = Math.max(boundedMin, Math.min(boundedMax, draft));
  useEffect(() => { if (open) { setDraft(safeValue); setDraftSecond(Number(value.split(":")[2] ?? "0")); } }, [open, safeValue, value]);
  const hour = Math.floor(selected / 60);
  const minute = selected % 60;
  const second = open ? draftSecond : Number(value.split(":")[2] ?? "0");
  const hours = Array.from({ length: Math.floor(boundedMax / 60) - Math.floor(boundedMin / 60) + 1 }, (_, index) => Math.floor(boundedMin / 60) + index);
  const minutes = Array.from({ length: 60 }, (_, index) => index).filter((item) => hour * 60 + item >= boundedMin && hour * 60 + item <= boundedMax);
  const isBlocked = (minuteOfDay: number) => blockedIntervals.some((interval) => minuteOfDay >= interval.startMinute && minuteOfDay < interval.endMinute);
  const disabledHours = hours.filter((item) => {
    const allowedMinutes = Array.from({ length: 60 }, (_, index) => item * 60 + index).filter((minuteOfDay) => minuteOfDay >= boundedMin && minuteOfDay <= boundedMax);
    return allowedMinutes.length > 0 && allowedMinutes.every(isBlocked);
  });
  const disabledMinutes = minutes.filter((item) => isBlocked(hour * 60 + item));
  function chooseHour(nextHour: number) {
    const allowed = Array.from({ length: 60 }, (_, item) => nextHour * 60 + item)
      .filter((item) => item >= boundedMin && item <= boundedMax && !isBlocked(item));
    const next = allowed.sort((a, b) => Math.abs(a % 60 - minute) - Math.abs(b % 60 - minute))[0];
    if (next !== undefined) setDraft(next);
  }
  function chooseMinute(nextMinute: number) {
    setDraft(Math.max(boundedMin, Math.min(boundedMax, hour * 60 + nextMinute)));
  }
  return <div className="time-wheel-field">
    <span className="time-wheel-field-label">{label}</span>
    <button type="button" className="time-wheel-trigger" aria-label={label} aria-expanded={open} onClick={() => { setDraft(safeValue); setOpen(!open); }}><Clock3 />{formatTime(safeValue)}{seconds ? `:${String(second).padStart(2, "0")}` : ""}</button>
    {open && <div className="time-wheel-popover">
      <div className="time-wheel-columns"><Wheel label="Hour" values={hours} selected={hour} onSelect={chooseHour} disabledValues={disabledHours} /><span className="time-wheel-separator">:</span><Wheel label="Minute" values={minutes} selected={minute} onSelect={chooseMinute} disabledValues={disabledMinutes} />{seconds && <><span className="time-wheel-separator">:</span><Wheel label="Second" values={Array.from({ length: 60 }, (_, index) => index)} selected={second} onSelect={setDraftSecond} /></>}</div>
      <div className="time-wheel-actions"><button type="button" className="secondary" onClick={() => setOpen(false)}><X />Cancel</button><button type="button" className="primary" disabled={isBlocked(selected)} onClick={() => { onChange(`${formatTime(selected)}${seconds ? `:${String(second).padStart(2, "0")}` : ""}`); setOpen(false); }}><Check />Set time</button></div>
    </div>}
  </div>;
}
