import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { Auth0Provider } from "@auth0/auth0-react";
import { App } from "./App";
import { Auth0SessionProvider } from "./auth/Auth0SessionProvider";
import { createDevelopmentAuthSession } from "./auth/development";
import { getAuth0Config, isExplicitDevelopmentAuth } from "./auth/config";
import "./styles.css";

function ConfigurationError() {
  return <main className="content"><div className="card"><h1>Authentication configuration required</h1><p>Set the Auth0 Vite environment variables before starting the frontend.</p></div></main>;
}

function Root() {
  const config = getAuth0Config();
  if (isExplicitDevelopmentAuth()) return <App authSession={createDevelopmentAuthSession()} />;
  if (!config) return <ConfigurationError />;
  return (
    <Auth0Provider
      authorizationParams={{
        audience: config.audience,
        redirect_uri: config.redirectUri,
        scope: "openid profile email",
      }}
      cacheLocation="memory"
      clientId={config.clientId}
      domain={config.domain}
      useRefreshTokens
    >
      <Auth0SessionProvider config={config}>
        <App />
      </Auth0SessionProvider>
    </Auth0Provider>
  );
}

createRoot(document.getElementById("root")!).render(<StrictMode><Root /></StrictMode>);
