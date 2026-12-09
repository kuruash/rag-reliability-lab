import { render, screen } from "@testing-library/react";
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { AuthSessionContext } from "./AuthSessionContext";
import { Auth0SessionProvider } from "./Auth0SessionProvider";
import type { Auth0Config } from "./config";

const auth0 = vi.hoisted(() => ({
  error: null as Error | null,
  getAccessTokenSilently: vi.fn().mockResolvedValue("auth0-api-token"),
  isAuthenticated: true,
  isLoading: false,
  loginWithRedirect: vi.fn().mockResolvedValue(undefined),
  logout: vi.fn(),
  user: { email: "researcher@example.com" },
}));

vi.mock("@auth0/auth0-react", () => ({ useAuth0: () => auth0 }));

const config: Auth0Config = {
  domain: "rag-lab.us.auth0.com",
  clientId: "public-client-id",
  audience: "https://api.rag-reliability-lab.dev",
  redirectUri: "http://localhost:5173",
};

function Probe() {
  const [error, setError] = useState<string | null>(null);
  return <AuthSessionContext.Consumer>{(value) => (
    <div>
      <span>{value?.userEmail}</span>
      <button onClick={() => void value?.getAccessToken().catch((caught: Error) => setError(caught.message))} type="button">Get token</button>
      <button onClick={() => void value?.signIn()} type="button">Sign in</button>
      <button onClick={value?.signOut} type="button">Sign out</button>
      {error && <p role="alert">{error}</p>}
    </div>
  )}</AuthSessionContext.Consumer>;
}

describe("Auth0SessionProvider", () => {
  it("exposes Auth0 state, injects the API audience, and supports login/logout", async () => {
    const user = userEvent.setup();
    render(<Auth0SessionProvider config={config}><Probe /></Auth0SessionProvider>);
    expect(screen.getByText("researcher@example.com")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Get token" }));
    expect(auth0.getAccessTokenSilently).toHaveBeenCalledWith({ authorizationParams: { audience: config.audience } });
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(auth0.loginWithRedirect).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    expect(auth0.logout).toHaveBeenCalledWith({ logoutParams: { returnTo: config.redirectUri } });
  });

  it("hides SDK token errors behind a safe authentication error", async () => {
    auth0.getAccessTokenSilently.mockRejectedValueOnce(new Error("sensitive SDK details"));
    render(<Auth0SessionProvider config={config}><Probe /></Auth0SessionProvider>);
    await userEvent.setup().click(screen.getByRole("button", { name: "Get token" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Unable to acquire an API access token.");
    expect(screen.queryByText("sensitive SDK details")).not.toBeInTheDocument();
    expect(auth0.getAccessTokenSilently).toHaveBeenLastCalledWith({ authorizationParams: { audience: config.audience } });
  });
});
