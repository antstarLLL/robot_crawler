import React from "react";
import ReactDOM from "react-dom/client";
import { App, ConfigProvider, theme } from "antd";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import MidplatformShell from "./App";
import { ErrorBoundary } from "./ErrorBoundary";
import "antd/dist/reset.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { retry: 1, refetchOnWindowFocus: true },
  },
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <ConfigProvider theme={{ algorithm: theme.defaultAlgorithm }}>
        <App>
          <ErrorBoundary>
            <MidplatformShell />
          </ErrorBoundary>
        </App>
      </ConfigProvider>
    </QueryClientProvider>
  </React.StrictMode>,
);
