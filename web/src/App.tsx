import { accountFetch as fetch } from "./lib/accountFetch";
import { useCallback, useEffect, useRef, useState } from "react";
import { IconMenu2 } from "@tabler/icons-react";
import { AccountPage } from "./components/AccountPage";
import { AgentFormPage } from "./components/AgentFormPage";
import { ApplicationFormPage } from "./components/ApplicationFormPage";
import { ApplicationView } from "./components/ApplicationView";
import { ArchivedSessionsDialog } from "./components/ArchivedSessionsDialog";
import { ChatView } from "./components/ChatView";
import { ConnectorsPage } from "./components/ConnectorsPage";
import { FileViewerDialog } from "./components/FileViewerDialog";
import { HarnessPage } from "./components/HarnessPage";
import { MonitorPage } from "./components/MonitorPage";
import { OctopusLogo } from "./components/OctopusLogo";
import { SchedulesPage } from "./components/SchedulesPage";
import { SettingsDialog } from "./components/SettingsDialog";
import { SidebarAccount } from "./components/SidebarAccount";
import { SidebarAgents } from "./components/SidebarAgents";
import { SidebarApplications } from "./components/SidebarApplications";
import { SidebarEdgeToggle } from "./components/SidebarEdgeToggle";
import { SidebarManage } from "./components/SidebarManage";
import { SignIn } from "./components/SignIn";
import { UsagePage } from "./components/UsagePage";
import { useViewportHeight } from "./hooks/useViewportHeight";
import { isMobileDrawerViewport, subscribeDesktopSidebar } from "./lib/layoutBreakpoint";
import { loadIdentity } from "./lib/loadIdentity";
import { RequestDeadline } from "./lib/requestDeadline";
import { useWebSocket } from "./hooks/useWebSocket";
import { commitBrowserLogin, useSessionStore } from "./stores/sessionStore";

function App() {
  useViewportHeight();
  const token = useSessionStore((s) => s.token);
  const accountGeneration = useSessionStore((s) => s.accountGeneration);

  if (!token) return <SignIn onSignedIn={commitBrowserLogin} />;

  return <AuthenticatedApp key={accountGeneration} />;
}

function AuthenticatedApp() {
  const { sendMessage, interrupt, answerQuestion, snoozeQuestion, cancelCompact } =
    useWebSocket();
  // Re-asked when the bearer changes, which includes claiming the install.
  const token = useSessionStore((s) => s.token);
  useEffect(() => {
    void loadIdentity();
  }, [token]);
  // And whenever the tab comes back to the foreground. A phone that was asleep
  // during a server restart returns to a page whose token may have lapsed;
  // re-checking here turns that into a clean trip to sign-in (loadIdentity
  // drops a 401'd token) instead of a stuck, dataless main view.
  useEffect(() => {
    const recheck = () => {
      if (document.visibilityState === "visible") void loadIdentity();
    };
    document.addEventListener("visibilitychange", recheck);
    window.addEventListener("focus", recheck);
    return () => {
      document.removeEventListener("visibilitychange", recheck);
      window.removeEventListener("focus", recheck);
    };
  }, []);
  const sidebarOpen = useSessionStore((s) => s.sidebarOpen);
  const setSidebarOpen = useSessionStore((s) => s.setSidebarOpen);
  const connected = useSessionStore((s) => s.connected);
  const mainView = useSessionStore((s) => s.mainView);
  const sidebarCollapsed = useSessionStore((s) => s.sidebarCollapsed);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [archivedOpen, setArchivedOpen] = useState(false);
  const [signOutError, setSignOutError] = useState(false);
  const mountedRef = useRef(true);
  const mainAreaRef = useRef<HTMLDivElement>(null);
  const drawerModalOrigin = useRef<{
    accountGeneration: number;
    mainView: ReturnType<typeof useSessionStore.getState>["mainView"];
    activeSessionId: string | null;
    activeApplicationId: string | null;
  } | null>(null);
  const focusReturnFrame = useRef<number | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (focusReturnFrame.current !== null) cancelAnimationFrame(focusReturnFrame.current);
    };
  }, []);

  useEffect(() => subscribeDesktopSidebar((isDesktop) => {
    if (isDesktop) useSessionStore.getState().setSidebarOpen(false);
  }), []);

  const captureDrawerModalOrigin = useCallback(() => {
    const state = useSessionStore.getState();
    if (!state.sidebarOpen || !isMobileDrawerViewport()) return;
    drawerModalOrigin.current = {
      accountGeneration: state.accountGeneration,
      mainView: state.mainView,
      activeSessionId: state.activeSessionId,
      activeApplicationId: state.activeApplicationId,
    };
  }, []);

  const scheduleDrawerFocusReturn = useCallback((origin: NonNullable<typeof drawerModalOrigin.current>) => {
    if (focusReturnFrame.current !== null) cancelAnimationFrame(focusReturnFrame.current);
    focusReturnFrame.current = requestAnimationFrame(() => {
      focusReturnFrame.current = null;
      if (!mountedRef.current || !isMobileDrawerViewport()) return;
      const state = useSessionStore.getState();
      if (state.accountGeneration !== origin.accountGeneration ||
          state.mainView !== origin.mainView ||
          state.activeSessionId !== origin.activeSessionId ||
          state.activeApplicationId !== origin.activeApplicationId ||
          state.viewer !== null) return;
      if (document.querySelector('[role="dialog"][data-state="open"]')) return;
      const active = document.activeElement;
      const insideMain = active instanceof HTMLElement && mainAreaRef.current?.contains(active);
      if (insideMain && active !== mainAreaRef.current) return;
      const menu = mainAreaRef.current?.querySelector<HTMLElement>(".btn-menu");
      if (menu && menu.getClientRects().length > 0 && !menu.closest(".hidden, [hidden], [inert]")) {
        menu.focus({ preventScroll: true });
      } else {
        mainAreaRef.current?.focus({ preventScroll: true });
      }
    });
  }, []);

  const openSettingsFromSidebar = useCallback(() => {
    captureDrawerModalOrigin();
    useSessionStore.getState().setSidebarOpen(false);
    setSettingsOpen(true);
  }, [captureDrawerModalOrigin]);

  const openArchivedFromSidebar = useCallback(() => {
    captureDrawerModalOrigin();
    useSessionStore.getState().setSidebarOpen(false);
    setArchivedOpen(true);
  }, [captureDrawerModalOrigin]);

  const handleDrawerModalCloseFocus = useCallback((event: Event) => {
    const origin = drawerModalOrigin.current;
    drawerModalOrigin.current = null;
    if (!origin || !isMobileDrawerViewport()) return;
    event.preventDefault();
    scheduleDrawerFocusReturn(origin);
  }, [scheduleDrawerFocusReturn]);

  useEffect(() => useSessionStore.subscribe((state, previous) => {
    if (state.viewer !== null && previous.viewer === null && previous.sidebarOpen && isMobileDrawerViewport()) {
      drawerModalOrigin.current = {
        accountGeneration: state.accountGeneration,
        mainView: state.mainView,
        activeSessionId: state.activeSessionId,
        activeApplicationId: state.activeApplicationId,
      };
    } else if (state.viewer === null && previous.viewer !== null) {
      const origin = drawerModalOrigin.current;
      drawerModalOrigin.current = null;
      if (origin && isMobileDrawerViewport()) scheduleDrawerFocusReturn(origin);
    }
  }), [scheduleDrawerFocusReturn]);

  const signOut = async () => {
    const { token: bearer, accountGeneration } = useSessionStore.getState();
    if (!bearer) return;
    setSignOutError(false);
    const deadline = new RequestDeadline();
    try {
      // Bound the browser's wait and let the keepalive request continue.
      await deadline.wait(fetch(`${window.location.origin}/api/auth/logout`, {
        method: "POST",
        headers: { Authorization: `Bearer ${bearer}` },
        keepalive: true,
      }));
    } catch {
      // The original login can still sign out locally when the server is unreachable.
    } finally {
      deadline.finish();
    }
    try {
      const cleared = await commitBrowserLogin("", () => {
        const current = useSessionStore.getState();
        return current.token === bearer && current.accountGeneration === accountGeneration;
      });
      if (cleared) window.location.reload();
    } catch {
      setSignOutError(true);
    }
  };
  const toggleSidebar = () => setSidebarOpen(!sidebarOpen);

  return (
    <div className={`app-layout ${sidebarCollapsed ? "sidebar-collapsed" : ""}`}>
      <aside
        className={`sidebar ${sidebarOpen ? "open" : ""} ${
          sidebarCollapsed ? "collapsed" : ""
        }`}
        aria-label="Sidebar"
      >
        {/* Brand lockup. The mark is untouched — same artwork, same 22px, same
         * brand navy it has always been; only the wordmark beside it follows
         * the console design. */}
        <div className="sidebar-brand flex h-12 shrink-0 items-center gap-2.5 px-[18px]">
          <OctopusLogo size={22} className="shrink-0" />
          <span className="brand-name truncate text-[17px] font-bold text-gray-950">
            Octopus
          </span>
          <button
            type="button"
            className="ml-auto inline-flex size-8 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-gray-100 md:hidden"
            onClick={() => setSidebarOpen(false)}
            aria-label="Close sidebar"
          >
            <IconMenu2 size={18} />
          </button>
        </div>

        {/* Workspace (what you made) above, system (what runs it) below. */}
        <nav className="sidebar-nav flex min-h-0 flex-1 flex-col overflow-y-auto px-3 pb-3">
          <SidebarAgents />
          <SidebarApplications />
          <SidebarManage />
        </nav>

        <div className="sidebar-account-bar shrink-0 border-t border-gray-300 px-3 py-2.5">
          {signOutError && <p role="alert" className="mb-2 text-xs text-destructive">Browser storage could not clear this sign-in. Try signing out again.</p>}
          <SidebarAccount
            onSignOut={signOut}
            onOpenSettings={openSettingsFromSidebar}
            onOpenArchivedSessions={openArchivedFromSidebar}
          />
        </div>
      </aside>

      <SidebarEdgeToggle />

      {/* ChatView stays mounted behind every other view — it owns the composer
       * draft, the scroll position and pending attachments, and unmounting it
       * on a trip to Schedules would throw all of that away. */}
      <div ref={mainAreaRef} tabIndex={-1} className="main-area outline-none">
        <div
          className={`main-pane flex min-h-0 flex-1 flex-col ${
            mainView === "chat" ? "" : "hidden"
          }`}
        >
          <ChatView
            sendMessage={sendMessage}
            interrupt={interrupt}
            cancelCompact={cancelCompact}
            answerQuestion={answerQuestion}
            snoozeQuestion={snoozeQuestion}
            connected={connected}
            onToggleSidebar={toggleSidebar}
            onOpenSchedules={() =>
              useSessionStore.getState().openManage("schedules")
            }
          />
        </div>
        {mainView === "application" && (
          <ApplicationView onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "application-create" && (
          <ApplicationFormPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "agent-form" && (
          <AgentFormPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "schedules" && (
          <SchedulesPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "connectors" && (
          <ConnectorsPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "harness" && (
          <HarnessPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "usage" && (
          <UsagePage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "monitor" && (
          <MonitorPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "account" && (
          <AccountPage onToggleSidebar={toggleSidebar} />
        )}
      </div>

      {sidebarOpen && (
        <div className="sidebar-overlay" onClick={() => setSidebarOpen(false)} />
      )}

      <SettingsDialog
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        onSignOut={signOut}
        onCloseAutoFocus={handleDrawerModalCloseFocus}
      />
      <ArchivedSessionsDialog
        open={archivedOpen}
        onOpenChange={setArchivedOpen}
        onCloseAutoFocus={handleDrawerModalCloseFocus}
      />
      <FileViewerDialog />
    </div>
  );
}

export default App;
