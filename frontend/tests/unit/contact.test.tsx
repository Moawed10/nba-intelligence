import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { FanPosts } from "@/lib/api/types";

const POSTS = {
  source: "Bluesky",
  posts: [
    {
      url: "https://bsky.app/profile/fan.example.com/post/abc",
      author_handle: "fan.example.com",
      author_name: "A Fan",
      text: "What a game tonight",
      posted_at: "2026-11-30T20:00:00Z",
      likes: 10,
      reposts: 2,
      replies: 1,
    },
  ],
} as unknown as FanPosts;

async function renderPosts() {
  vi.resetModules();
  const { FanPostsSection } = await import("@/app/teams/[id]/fan-posts");
  render(<FanPostsSection data={POSTS} teamName="Boston Celtics" />);
}

afterEach(() => vi.unstubAllEnvs());

describe("contact address", () => {
  it("builds a mail link with spaces and line breaks encoded", async () => {
    const { mailto } = await import("@/lib/contact");
    expect(mailto("hi@example.com", "Report a fan post", "a b\nc")).toBe(
      "mailto:hi@example.com?subject=Report%20a%20fan%20post&body=a%20b%0Ac",
    );
  });

  it("lets readers report a fan post when an address is set", async () => {
    vi.stubEnv("NEXT_PUBLIC_CONTACT_EMAIL", " hi@example.com ");
    await renderPosts();
    const report = screen.getByRole("link", { name: /^Report\s*this post by @fan\.example\.com$/ });
    const href = report.getAttribute("href")!;
    expect(href.startsWith("mailto:hi@example.com?subject=Report%20a%20fan%20post")).toBe(true);
    expect(decodeURIComponent(href)).toContain("https://bsky.app/profile/fan.example.com/post/abc");
    expect(screen.getByText(/reviewed and removed if it breaks the rules/)).toBeTruthy();
  });

  it("shows no report link when no address is set", async () => {
    vi.stubEnv("NEXT_PUBLIC_CONTACT_EMAIL", "");
    await renderPosts();
    expect(screen.queryByRole("link", { name: /Report/ })).toBeNull();
    expect(screen.queryByText(/reviewed and removed/)).toBeNull();
  });
});
