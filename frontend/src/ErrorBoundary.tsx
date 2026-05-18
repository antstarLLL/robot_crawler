import React, { Component, type ErrorInfo, type ReactNode } from "react";
import { Alert, Typography } from "antd";

type Props = { children: ReactNode };
type State = { error: Error | null };

/** 捕获子树渲染错误，避免整页白屏且无提示 */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  override componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("[ErrorBoundary]", error, info.componentStack);
  }

  override render() {
    if (this.state.error) {
      return (
        <div style={{ padding: 24, maxWidth: 960 }}>
          <Alert
            type="error"
            showIcon
            message="页面渲染出错"
            description={
              <Typography.Paragraph style={{ marginBottom: 0, whiteSpace: "pre-wrap", fontFamily: "monospace" }}>
                {this.state.error.message}
                {"\n\n"}
                {this.state.error.stack}
              </Typography.Paragraph>
            }
          />
        </div>
      );
    }
    return this.props.children;
  }
}
