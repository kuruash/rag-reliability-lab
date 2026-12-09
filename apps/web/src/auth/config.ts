export interface Auth0Config {
  domain: string;
  clientId: string;
  audience: string;
  redirectUri: string;
}
const authMode = import.meta.env.VITE_AUTH_MODE ?? "auth0";

export function isExplicitDevelopmentAuth(): boolean {
  return import.meta.env.DEV && authMode === "development";
}

export function getAuth0Config(): Auth0Config | null {
  if (isExplicitDevelopmentAuth()) return null;
  const domain = import.meta.env.VITE_AUTH0_DOMAIN?.trim();
  const clientId = import.meta.env.VITE_AUTH0_CLIENT_ID?.trim();
  const audience = import.meta.env.VITE_AUTH0_AUDIENCE?.trim();
  const redirectUri = import.meta.env.VITE_AUTH0_REDIRECT_URI?.trim();
  if (!domain || !clientId || !audience || !redirectUri) return null;
  return { domain, clientId, audience, redirectUri };
}
