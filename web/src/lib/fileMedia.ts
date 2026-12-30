const raster = /^image\/(?:png|apng|gif|jpe?g|webp|avif|bmp|x-icon|vnd\.microsoft\.icon)$/i;

function svgName(name: string) {
  return /\.svgz?$/i.test(name);
}

function svgPath(url: string) {
  if (!url) return false;
  const parsed = new URL(url, window.location.origin);
  // URLSearchParams has already decoded the path argument. The pathname
  // is still escaped and must be checked even when a query is present.
  if (parsed.searchParams.getAll("path").some(svgName)) return true;
  try {
    return svgName(decodeURIComponent(parsed.pathname));
  } catch {
    return true;
  }
}

export function mediaType(blob: Blob) {
  return blob.type.split(";", 1)[0].trim().toLowerCase();
}

export function needsIsolation(blob: Blob, request: string, response: string, ...names: (string | undefined)[]) {
  return /[+/]xml$/.test(mediaType(blob)) || names.some(name => name && svgName(name)) || svgPath(request) || svgPath(response);
}

export function dataUrl(blob: Blob, signal: AbortSignal): Promise<string> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    const abort = () => reader.abort();
    reader.onloadend = () => {
      signal.removeEventListener("abort", abort);
      if (signal.aborted) reject(signal.reason);
      else if (typeof reader.result === "string") resolve(reader.result);
      else reject(new Error("Couldn't load the preview."));
    };
    signal.addEventListener("abort", abort, { once: true });
    reader.readAsDataURL(blob);
  });
}

export function imageUrl(image: Blob, signal: AbortSignal, request: string, response: string, ...names: (string | undefined)[]) {
  signal.throwIfAborted();
  if (needsIsolation(image, request, response, ...names)) {
    return dataUrl(image.slice(0, image.size, "image/svg+xml"), signal);
  }
  // Only known raster formats may become same-origin documents via the
  // browser's image menu. Unknown formats can still render as opaque data.
  return raster.test(mediaType(image)) ? URL.createObjectURL(image) : dataUrl(image, signal);
}

export function releaseImage(url: string) {
  if (url.startsWith("blob:")) URL.revokeObjectURL(url);
}
