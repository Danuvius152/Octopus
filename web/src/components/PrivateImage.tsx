import { useEffect, useState, type ImgHTMLAttributes } from "react";
import { readPrivateFile, type FileTarget } from "../lib/privateFile";
import { imageUrl, releaseImage } from "../lib/fileMedia";

type Props = Omit<ImgHTMLAttributes<HTMLImageElement>, "src"> & FileTarget & {
  token: string; filename?: string; onFailure?: () => void;
};

export function PrivateImage({ url, attachment, token, fragment = "", filename, alt, onFailure, ...props }: Props) {
  const [src, setSrc] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let retained: string | undefined;
    void (async () => {
      const file = await readPrivateFile({ url, attachment }, token, signal);
      const source = await imageUrl(file.blob, signal, url, file.responseUrl, filename, file.filename);
      try {
        file.check();
      } catch (error) {
        releaseImage(source);
        throw error;
      }
      retained = source;
      setSrc(source);
    })().catch(() => {
      // Preserve the original alt text and layout even if access was revoked.
      if (!signal.aborted) {
        setSrc(undefined);
        onFailure?.();
      }
    });
    return () => {
      controller.abort();
      if (retained) releaseImage(retained);
    };
  }, [url, attachment, token, filename, onFailure]);
  return <img {...props} alt={alt} src={src && src + fragment} />;
}
