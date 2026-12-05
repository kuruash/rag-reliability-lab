export const MAX_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024;

export async function validatePdfFile(file: File): Promise<string | null> {
  if (file.type !== "application/pdf") return "Select a PDF file.";
  if (file.size > MAX_UPLOAD_SIZE_BYTES) return "PDF uploads must be 10 MiB or smaller.";
  const signature = new Uint8Array(await file.slice(0, 5).arrayBuffer());
  const validSignature = "%PDF-".split("").every((character, index) => signature[index] === character.charCodeAt(0));
  return validSignature ? null : "The selected file does not have a valid PDF signature.";
}
