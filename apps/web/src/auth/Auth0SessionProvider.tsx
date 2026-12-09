import { useCallback, useMemo, type ReactNode } from "react";
import { useAuth0 } from "@auth0/auth0-react";
import { AuthSessionContext } from "./AuthSessionContext";
import type { Auth0Config } from "./config";
import { AuthTokenError, type AuthSession } from "./types";

interface Auth0SessionProviderProps {
  config: Auth0Config;
  children: ReactNode;
}
export function Auth0SessionProvider({ config, children }: Auth0SessionProviderProps) {
  const {
    error,
    getAccessTokenSilently,
    isAuthenticated,
    isLoading,
    loginWithRedirect,
    logout,
    user,
  } = useAuth0();

  const getAccessToken = useCallback(async () => {
    try {
      return (await getAccessTokenSilently({
        authorizationParams: { audience: config.audience },
      })) ?? null;
    } catch {
      throw new AuthTokenError();
    }
  }, [config.audience, getAccessTokenSilently]);

  const session = useMemo<AuthSession>(() => ({
    isLoading,
    isAuthenticated,
    userEmail: typeof user?.email === "string" ? user.email : null,
    error: error instanceof Error ? error : error ? new Error("Authentication failed.") : null,
    getAccessToken,
    signIn: async () => { await loginWithRedirect(); },
    signOut: () => logout({ logoutParams: { returnTo: config.redirectUri } }),
  }), [config.redirectUri, error, getAccessToken, isAuthenticated, isLoading, loginWithRedirect, logout, user?.email]);

  return <AuthSessionContext.Provider value={session}>{children}</AuthSessionContext.Provider>;
}
