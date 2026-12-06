import { render, screen } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { Logo, LogoMark } from "./Logo";

describe("the logo", () => {
  it("is the hexagon with a white H and the lowercase wordmark, decorative beside the word", () => {
    const { container } = render(<Logo />);
    expect(screen.getByText("hermetic")).toHaveClass("wordmark");
    const svg = container.querySelector("svg") as SVGElement;
    expect(svg).toHaveAttribute("aria-hidden", "true");
    expect(container.querySelectorAll("polygon")).toHaveLength(1);
    const bars = [...container.querySelectorAll("rect")];
    expect(bars).toHaveLength(3); // two stems and the seal
    for (const bar of bars) expect(bar).toHaveAttribute("fill", "#fff");
  });

  it("names itself when it stands alone", () => {
    render(<LogoMark size={64} label="Hermetic" />);
    const mark = screen.getByRole("img", { name: "Hermetic" });
    expect(mark).toHaveAttribute("width", "64");
  });

  it("is the same mark in the favicon, which index.html links", () => {
    const root = join(import.meta.dirname, "..", "..");
    expect(readFileSync(join(root, "index.html"), "utf8")).toContain('<link rel="icon" type="image/svg+xml" href="/favicon.svg" />');
    const icon = readFileSync(join(root, "public", "favicon.svg"), "utf8");
    expect(icon).toContain('points="24,4 41.3,14 41.3,34 24,44 6.7,34 6.7,14"');
    expect(icon).toContain('fill="#4f46e5"');
    expect(icon).not.toMatch(/<style|<script|onload/);
  });
});
