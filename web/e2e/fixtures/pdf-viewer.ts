import { createElement } from "react";
import { createRoot } from "react-dom/client";
import { FileViewerDialog } from "../../src/components/FileViewerDialog";
import { useSessionStore } from "../../src/stores/sessionStore";
import "../../src/styles/tokens.css";
import "../../src/index.css";

const params = new URLSearchParams(location.search);
const session = params.get("session");
const path = params.get("path");
if (!session || !path) throw new Error("The PDF viewer fixture requires a session and path");

useSessionStore.getState().setToken("pdf-viewer-fixture");
useSessionStore.getState().openViewer(session, path);
createRoot(document.getElementById("root")!).render(createElement(FileViewerDialog));
