export interface AuthSession {
  isLoading: boolean;
  isAuthenticated: boolean;
  userEmail: string | null;
  error: Error | null;
  getAccessToken: () => Promise<string | null>;
  signIn: () => Promise<void>;
  signOut: () => void;
}
export class AuthTokenError extends Error {
  constructor() {
    super("Unable to acquire an API access token. Please sign in again.");
    this.name = "AuthTokenError";
  }
}
