import { Buffer } from "node:buffer";
import { StringDecoder } from "node:string_decoder";

export class ProgressTail {
  readonly blocks: string[] = [];
  gap = false;
  truncated = false;
  #bytes = 0;

  append(parts: readonly { readonly type: string; readonly text?: string }[]): void {
    for (const part of parts) {
      if (part.type !== "text" || !part.text?.trim()) continue;
      const bytes = Buffer.from(part.text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, ""));
      const text = new StringDecoder("utf8").write(bytes.subarray(0, 3072));
      this.truncated ||= bytes.length > 3072;
      this.blocks.push(text);
      this.#bytes += Buffer.byteLength(text);
      while (this.blocks.length > 1 && (this.blocks.length > 3 || this.#bytes > 3072)) {
        this.#bytes -= Buffer.byteLength(this.blocks.shift()!);
        this.gap = true;
      }
    }
  }
}
