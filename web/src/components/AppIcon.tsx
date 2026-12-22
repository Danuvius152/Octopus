import { useState } from "react";

import type { Application } from "../stores/sessionStore";
import { cn } from "../lib/utils";

const FALLBACK = "🪟";

/** An Application's icon, in the one place that decides what it is.
 *
 * Three sources, in order:
 *
 *   1. `icon` — an emoji the user typed. Theirs, so it always wins.
 *   2. `icon_src` — the app's own icon, discovered from its files after each
 *      build. Either a path inside the app directory, or a `data:` URI the
 *      page inlined.
 *   3. `🪟` — the fallback, which is what every generated app looked like
 *      before this existed.
 *
 * A file is served through `/apps/{id}/…`, versioned by `last_built_at` so a
 * rebuild requests the updated icon even when its path is unchanged.
 *
 * Rendered with `<img>`, never inlined into the DOM: an SVG's scripts don't
 * execute through an `img` tag, and an app's icon is content we didn't write.
 */
export function AppIcon({
  app,
  size = "sm",
  className,
}: {
  app: Pick<Application, "id" | "icon" | "icon_src" | "last_built_at">;
  size?: "sm" | "lg";
  className?: string;
}) {
  const tile = cn("tile tile-plain", size === "lg" && "tile-lg", className);

  if (app.icon) {
    return <span className={tile}>{app.icon}</span>;
  }

  if (app.icon_src) {
    const src = app.icon_src.startsWith("data:")
      ? app.icon_src
      : `/apps/${encodeURIComponent(app.id)}/${app.icon_src
          .split("/")
          .map(encodeURIComponent)
          .join("/")}?v=${encodeURIComponent(app.last_built_at ?? "")}`;
    return <AppIconImage key={src} src={src} tile={tile} />;
  }

  return <span className={tile}>{FALLBACK}</span>;
}

function AppIconImage({ src, tile }: { src: string; tile: string }) {
  const [failed, setFailed] = useState(false);
  if (failed) return <span className={tile}>{FALLBACK}</span>;
  return <img className={cn(tile, "tile-img")} src={src} alt="" aria-hidden onError={() => setFailed(true)} />;
}
