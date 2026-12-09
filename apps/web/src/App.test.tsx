import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiClient } from "./api/client";
import type { AuthSession } from "./auth/types";
import { App } from "./App";

function authSession(overrides: Partial<AuthSession> = {}): AuthSession {
  return {
    isLoading: false,
    isAuthenticated: true,
    userEmail: "researcher@example.com",
    error: null,
    getAccessToken: vi.fn().mockResolvedValue("test-token"),
    signIn: vi.fn().mockResolvedValue(undefined),
    signOut: vi.fn(),
    ...overrides,
  };
}

describe("App", () => {
  it("renders the foundation shell and its initial empty state", () => {
    render(<App apiClient={new ApiClient({ fetchImpl: vi.fn() })} authSession={authSession()} />);
    expect(screen.getByRole("heading", { name: "Document workspace" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Primary navigation" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Documents" })).toBeInTheDocument();
    expect(screen.getByText("Enter a document ID to inspect status, versions, or actions.")).toBeInTheDocument();
  });

  it("navigates between the shell sections", async () => {
    const { userEvent } = await import("@testing-library/user-event");
    const user = userEvent.setup();
    render(<App apiClient={new ApiClient({ fetchImpl: vi.fn() })} authSession={authSession()} />);
    await user.click(screen.getByRole("button", { name: "Search" }));
    expect(screen.getByRole("heading", { name: "Search" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Chat" }));
    expect(screen.getByRole("heading", { name: "Chat" })).toBeInTheDocument();
  });

  it("shows a loading state while Auth0 is initializing", () => {
    render(<App authSession={authSession({ isLoading: true, isAuthenticated: false })} />);
    expect(screen.getByText("Checking authentication…")).toBeInTheDocument();
  });

  it("shows sign in for unauthenticated users and invokes the provider", async () => {
    const { userEvent } = await import("@testing-library/user-event");
    const user = userEvent.setup();
    const signIn = vi.fn().mockResolvedValue(undefined);
    render(<App authSession={authSession({ isAuthenticated: false, signIn })} />);
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(signIn).toHaveBeenCalledOnce();
    expect(screen.queryByRole("navigation", { name: "Primary navigation" })).not.toBeInTheDocument();
  });

  it("protects the shell and exposes logout through the auth provider", async () => {
    const { userEvent } = await import("@testing-library/user-event");
    const user = userEvent.setup();
    const signOut = vi.fn();
    render(<App apiClient={new ApiClient({ fetchImpl: vi.fn() })} authSession={authSession({ signOut })} />);
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    expect(signOut).toHaveBeenCalledOnce();
  });
});
