import { Component, type ErrorInfo, type ReactNode } from "react";
import { Button } from "./ui/button";

export interface ChatErrorBoundaryProps {
  resetKey: string;
  rawText?: string;
  label?: string;
  children: ReactNode;
}

interface ChatErrorBoundaryState {
  hasError: boolean;
  prevResetKey: string;
  copied: boolean;
}

/** Extract non-empty raw text safely so malformed objects never throw outside the boundary. */
export function safeRawText(value: unknown): string | undefined {
  try {
    if (!value || typeof value !== "object") return undefined;
    const content = (value as { content?: unknown }).content;
    return typeof content === "string" && content.length > 0 ? content : undefined;
  } catch {
    return undefined;
  }
}

export class ChatErrorBoundary extends Component<ChatErrorBoundaryProps, ChatErrorBoundaryState> {
  private copyTimer: number | null = null;

  constructor(props: ChatErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, prevResetKey: props.resetKey, copied: false };
  }

  static getDerivedStateFromError(): Partial<ChatErrorBoundaryState> {
    return { hasError: true };
  }

  static getDerivedStateFromProps(
    props: ChatErrorBoundaryProps,
    state: ChatErrorBoundaryState,
  ): Partial<ChatErrorBoundaryState> | null {
    if (props.resetKey !== state.prevResetKey) {
      return { hasError: false, prevResetKey: props.resetKey, copied: false };
    }
    return null;
  }

  override componentDidCatch(_error: Error, _info: ErrorInfo) {
    // Contained locally so one bad row or block never blanks the transcript.
  }

  override componentWillUnmount() {
    if (this.copyTimer !== null) {
      window.clearTimeout(this.copyTimer);
      this.copyTimer = null;
    }
  }

  private readonly retry = () => {
    this.setState({ hasError: false, copied: false });
  };

  private readonly copyRaw = () => {
    const raw = this.props.rawText;
    if (typeof raw !== "string" || !raw.length || !navigator.clipboard?.writeText) return;
    void navigator.clipboard.writeText(raw).then(() => {
      this.setState({ copied: true });
      if (this.copyTimer !== null) window.clearTimeout(this.copyTimer);
      this.copyTimer = window.setTimeout(() => {
        this.copyTimer = null;
        this.setState({ copied: false });
      }, 1500);
    }).catch(() => {});
  };

  override render() {
    if (!this.state.hasError) return this.props.children;
    const raw = this.props.rawText;
    const hasRaw = typeof raw === "string" && raw.length > 0;
    return (
      <div
        role="alert"
        className="msg msg-render-error space-y-2 rounded-xl border border-danger-border bg-danger-bg/60 px-4 py-3 text-sm text-destructive"
      >
        <p>{this.props.label ?? "This message could not be displayed."}</p>
        <div className="flex flex-wrap gap-2">
          <Button type="button" size="sm" variant="outline" onClick={this.retry}>
            Retry display
          </Button>
          {hasRaw && (
            <Button type="button" size="sm" variant="outline" onClick={this.copyRaw}>
              {this.state.copied ? "Copied" : "Copy raw text"}
            </Button>
          )}
        </div>
      </div>
    );
  }
}
