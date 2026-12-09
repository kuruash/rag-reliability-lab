import type { AuthSession } from "./types";

/** Explicitly enabled only by VITE_AUTH_MODE=development in a non-production build. */
export function createDevelopmentAuthSession(): AuthSession {
  return {
    isLoading: false,
    isAuthenticated: true,
    userEmail: "development-user@example.invalid",
    error: null,
    getAccessToken: async () => null,
    signIn: async () => undefined,
    signOut: () => undefined,
  };
}
