import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import { authAwareErrorMessage } from "./errors";
import { AuthTokenError } from "./types";

describe("authAwareErrorMessage", () => {
  it("distinguishes expired sessions from forbidden memberships", () => {
    expect(authAwareErrorMessage(new ApiError("authentication required", 401), "fallback")).toContain("session");
    expect(authAwareErrorMessage(new ApiError("tenant access denied", 403), "fallback")).toContain("not authorized");
  });

  it("does not expose token acquisition details", () => {
    expect(authAwareErrorMessage(new AuthTokenError(), "fallback")).toBe("Unable to acquire an API access token. Please sign in again.");
  });
});
