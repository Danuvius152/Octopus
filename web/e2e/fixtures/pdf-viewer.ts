import { createElement } from "react";
import { createRoot } from "react-dom/client";
import { FileViewerDialog } from "../../src/components/FileViewerDialog";
import { commitBrowserLogin, useSessionStore } from "../../src/stores/sessionStore";
import "../../src/styles/tokens.css";
import "../../src/index.css";

const params = new URLSearchParams(location.search);
const session = params.get("session");
const path = params.get("path");
if (!session || !path) throw new Error("The PDF viewer fixture requires a session and path");

void commitBrowserLogin("pdf-viewer-fixture").then(() => {
  useSessionStore.getState().openViewer(session, path);
  createRoot(document.getElementById("root")!).render(createElement(FileViewerDialog));
});
