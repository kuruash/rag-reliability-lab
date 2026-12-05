import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiClient } from "./api/client";
import { App } from "./App";

describe("App", () => {
  it("renders the foundation shell and its initial empty state", () => {
    render(<App apiClient={new ApiClient({ fetchImpl: vi.fn() })} />);
    expect(screen.getByRole("heading", { name: "Document workspace" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Primary navigation" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Documents" })).toBeInTheDocument();
    expect(screen.getByText("Enter a document ID to inspect status, versions, or actions.")).toBeInTheDocument();
  });

  it("navigates between the shell sections", async () => {
    const { userEvent } = await import("@testing-library/user-event");
    const user = userEvent.setup();
    render(<App apiClient={new ApiClient({ fetchImpl: vi.fn() })} />);
    await user.click(screen.getByRole("button", { name: "Search" }));
    expect(screen.getByRole("heading", { name: "Search" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Chat" }));
    expect(screen.getByRole("heading", { name: "Chat" })).toBeInTheDocument();
  });
});
