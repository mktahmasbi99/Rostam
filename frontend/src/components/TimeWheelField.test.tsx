import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { TimeWheelField } from "./TimeWheelField";

describe("TimeWheelField", () => {
  it("uses a 24-hour hour and minute wheel and commits keyboard selection", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<TimeWheelField label="Start time" value="17:05" onChange={onChange} max={1438} />);
    await user.click(screen.getByRole("button", { name: "Start time" }));
    expect(screen.getByRole("spinbutton", { name: "Hour" })).toHaveAttribute("aria-valuenow", "17");
    expect(screen.getByRole("spinbutton", { name: "Minute" })).toHaveAttribute("aria-valuenow", "5");
    fireEvent.keyDown(screen.getByRole("spinbutton", { name: "Hour" }), { key: "ArrowUp" });
    await user.click(screen.getByRole("button", { name: "Set time" }));
    expect(onChange).toHaveBeenCalledWith("18:05");
  });

  it("limits the end wheel to at least one minute after the start", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<TimeWheelField label="End time" value="17:05" onChange={onChange} min={17 * 60 + 6} />);
    await user.click(screen.getByRole("button", { name: "End time" }));
    const minuteWheel = screen.getByRole("spinbutton", { name: "Minute" });
    expect(minuteWheel).toHaveAttribute("aria-valuemin", "6");
    expect(minuteWheel).toHaveAttribute("aria-valuenow", "6");
    await user.click(screen.getByRole("button", { name: "Set time" }));
    expect(onChange).toHaveBeenCalledWith("17:06");
  });
  it("updates throughout scrolling without resetting the native scroll position", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<TimeWheelField label="Start time" value="12:20" onChange={onChange} />);
    await user.click(screen.getByRole("button", { name: "Start time" }));
    const wheel = screen.getByRole("spinbutton", { name: "Minute" });
    const scroller = wheel.querySelector(".time-wheel-scroll")!;
    expect(scroller.scrollTop).toBe((4 * 60 + 20) * 36);
    fireEvent.scroll(scroller, { target: { scrollTop: (4 * 60 + 23) * 36 + 8 } });
    expect(wheel).toHaveAttribute("aria-valuenow", "23");
    expect(scroller.scrollTop).toBe((4 * 60 + 23) * 36 + 8);
    fireEvent.scroll(scroller, { target: { scrollTop: (4 * 60 + 30) * 36 } });
    expect(wheel).toHaveAttribute("aria-valuenow", "30");
    await user.click(screen.getByRole("button", { name: "Set time" }));
    expect(onChange).toHaveBeenCalledWith("12:30");
  });

  it("skips blocked times during scrolling and realigns for keyboard input", async () => {
    const user = userEvent.setup();
    render(<TimeWheelField label="Start time" value="12:20" onChange={vi.fn()} blockedIntervals={[{ startMinute: 12 * 60 + 21, endMinute: 12 * 60 + 25 }]} />);
    await user.click(screen.getByRole("button", { name: "Start time" }));
    const wheel = screen.getByRole("spinbutton", { name: "Minute" });
    const scroller = wheel.querySelector(".time-wheel-scroll")!;
    fireEvent.scroll(scroller, { target: { scrollTop: (4 * 60 + 22) * 36 } });
    expect(wheel).toHaveAttribute("aria-valuenow", "25");
    fireEvent.keyDown(wheel, { key: "ArrowDown" });
    expect(wheel).toHaveAttribute("aria-valuenow", "20");
    expect(scroller.scrollTop).toBe((4 * 60 + 20) * 36);
  });

  it("wraps all wheels independently in both directions across repeated rotations", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<TimeWheelField label="Time" value="23:59:59" seconds onChange={onChange} />);
    await user.click(screen.getByRole("button", { name: "Time" }));
    for (const [label, zero] of [["Hour", 0], ["Minute", 0], ["Second", 0]] as const) {
      const wheel = screen.getByRole("spinbutton", { name: label });
      fireEvent.keyDown(wheel, { key: "ArrowUp" });
      expect(wheel).toHaveAttribute("aria-valuenow", String(zero));
      fireEvent.keyDown(wheel, { key: "ArrowDown" });
      expect(wheel).toHaveAttribute("aria-valuenow", label === "Hour" ? "23" : "59");
      const scroller = wheel.querySelector(".time-wheel-scroll")!;
      const count = label === "Hour" ? 24 : 60;
      // Simulate native scrolling through several copies and the rebase.
      for (let i = 0; i < 3; i++) {
        const top = scroller.scrollTop;
        fireEvent.scroll(scroller, { target: { scrollTop: top + count * 36 } });
        expect(wheel).toHaveAttribute("aria-valuenow", String(count - 1));
      }
      fireEvent.keyDown(wheel, { key: "ArrowUp" });
      fireEvent.keyDown(wheel, { key: "ArrowUp" });
      expect(wheel).toHaveAttribute("aria-valuenow", "1");
    }
    await user.click(screen.getByRole("button", { name: "Set time" }));
    expect(onChange).toHaveBeenCalledWith("01:01:01");
  });

  it("rebases scrolling by whole rotations and skips blocked rows at the seam", async () => {
    const user = userEvent.setup();
    render(<TimeWheelField label="Time" value="14:59" onChange={vi.fn()}
      blockedIntervals={[{ startMinute: 14 * 60, endMinute: 14 * 60 + 2 }]} />);
    await user.click(screen.getByRole("button", { name: "Time" }));
    const wheel = screen.getByRole("spinbutton", { name: "Minute" });
    const scroller = wheel.querySelector(".time-wheel-scroll")!;
    fireEvent.scroll(scroller, { target: { scrollTop: (7 * 60 + 59) * 36 + 20 } });
    expect(scroller.scrollTop).toBe(4 * 60 * 36 - 16);
    expect(wheel).toHaveAttribute("aria-valuenow", "2");
    expect(screen.getByRole("spinbutton", { name: "Hour" })).toHaveAttribute("aria-valuenow", "14");
    fireEvent.keyDown(wheel, { key: "ArrowDown" });
    expect(wheel).toHaveAttribute("aria-valuenow", "59");
  });

  it("does not confirm a blocked initial time", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<TimeWheelField label="Time" value="12:20" onChange={onChange}
      blockedIntervals={[{ startMinute: 740, endMinute: 745 }]} />);
    await user.click(screen.getByRole("button", { name: "Time" }));
    expect(screen.getByRole("button", { name: "Set time" })).toBeDisabled();
    fireEvent.keyDown(screen.getByRole("spinbutton", { name: "Minute" }), { key: "ArrowUp" });
    await user.click(screen.getByRole("button", { name: "Set time" }));
    expect(onChange).toHaveBeenCalledWith("12:25");
  });

});
