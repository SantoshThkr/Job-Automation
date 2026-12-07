import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { NeedsYouCard } from "@/components/NeedsYouCard";
import { needsYouItem } from "./helpers";

vi.mock("next/link", () => ({ default: ({ href, children }: { href: string; children: React.ReactNode }) => <a href={href}>{children}</a> }));
vi.mock("@/lib/api", () => ({ api: { jobAction: vi.fn(), answerNeedsYou: vi.fn() } }));
afterEach(cleanup);

it("offers verification rather than retry for a prior submit even when screening questions remain", () => {
  render(<NeedsYouCard item={needsYouItem({ submit_attempted: true, stop_kind: "questions", verification: "uncertain" })} onChange={() => {}} />);
  expect(screen.queryByRole("button", { name: /^Retry$/ })).toBeNull();
  expect(screen.getByRole("button", { name: "Retry verification" })).toBeTruthy();
});

it("shows the actionable readiness hold and keeps safe pre-submission retry", () => {
  render(<NeedsYouCard item={needsYouItem({ submit_attempted: false, hold_category: "resume_readiness_failure" })} onChange={() => {}} />);
  expect(screen.getByText("resume readiness failure")).toBeTruthy();
  expect(screen.getByRole("button", { name: /^Retry$/ })).toBeTruthy();
});

it("explains that a manual handoff cannot grant workflow permission", () => {
  render(<NeedsYouCard item={needsYouItem({ problem: "Platform restriction: no permitted workflow recorded", why: "", questions: [] })} onChange={() => {}} />);
  expect(screen.getByText(/Manual application handoff/)).toBeTruthy();
  expect(screen.getByRole("link", { name: /Open/ })).toBeTruthy();
});
