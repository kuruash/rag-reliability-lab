import { describe, expect, it } from "vitest";
import { MAX_UPLOAD_SIZE_BYTES, validatePdfFile } from "./uploadValidation";

function file(name: string, content: string | Uint8Array, type = "application/pdf") {
  return new File([content as BlobPart], name, { type });
}

describe("validatePdfFile", () => {
  it("accepts a PDF signature within the backend size limit", async () => {
    await expect(validatePdfFile(file("policy.pdf", "%PDF-1.7\nbody"))).resolves.toBeNull();
  });

  it("rejects invalid type, signature, and size", async () => {
    await expect(validatePdfFile(file("policy.txt", "%PDF-", "text/plain"))).resolves.toContain("PDF");
    await expect(validatePdfFile(file("policy.pdf", "not a pdf"))).resolves.toContain("signature");
    const oversized = new File([new Uint8Array(MAX_UPLOAD_SIZE_BYTES + 1)], "large.pdf", { type: "application/pdf" });
    await expect(validatePdfFile(oversized)).resolves.toContain("10 MiB");
  });
});
