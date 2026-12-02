import React, { useEffect, useRef, useState } from "react";

let widgetsLoaderPromise = null;

function loadTwitterWidgets() {
  if (typeof window === "undefined") {
    return Promise.reject(new Error("No window"));
  }
  if (window.twttr?.widgets?.createTweet) {
    return Promise.resolve(window.twttr);
  }
  if (widgetsLoaderPromise) {
    return widgetsLoaderPromise;
  }

  widgetsLoaderPromise = new Promise((resolve, reject) => {
    const timeoutId = window.setTimeout(() => {
      reject(new Error("Timed out loading X embed script"));
    }, 8000);

    const finish = () => {
      window.clearTimeout(timeoutId);
      if (window.twttr?.widgets?.createTweet) {
        resolve(window.twttr);
      } else if (window.twttr?.ready) {
        window.twttr.ready((twttr) => resolve(twttr));
      } else {
        reject(new Error("X embed widgets unavailable"));
      }
    };

    const existing = document.querySelector('script[src="https://platform.twitter.com/widgets.js"]');
    if (existing) {
      existing.addEventListener("load", finish, { once: true });
      existing.addEventListener("error", () => {
        window.clearTimeout(timeoutId);
        reject(new Error("Failed to load X embed script"));
      }, { once: true });
      if (window.twttr?.widgets?.createTweet) {
        finish();
      }
      return;
    }

    const script = document.createElement("script");
    script.src = "https://platform.twitter.com/widgets.js";
    script.async = true;
    script.charset = "utf-8";
    script.onload = finish;
    script.onerror = () => {
      window.clearTimeout(timeoutId);
      widgetsLoaderPromise = null;
      reject(new Error("Failed to load X embed script"));
    };
    document.body.appendChild(script);
  });

  return widgetsLoaderPromise;
}

export function extractXPostId(clipUrl, explicitId = "") {
  const cleaned = String(explicitId || "").trim();
  if (/^\d+$/.test(cleaned)) return cleaned;
  const m = String(clipUrl || "").match(/\/status\/(\d+)/i);
  return m ? m[1] : "";
}

export default function XClipEmbed({ postId, clipUrl, clipText, handle }) {
  const containerRef = useRef(null);
  const [status, setStatus] = useState("loading"); // "loading" | "ready" | "error"
  const resolvedId = extractXPostId(clipUrl, postId);

  useEffect(() => {
    let cancelled = false;
    const container = containerRef.current;
    if (!container || !resolvedId) {
      setStatus("error");
      return undefined;
    }

    container.innerHTML = "";
    setStatus("loading");

    loadTwitterWidgets()
      .then((twttr) => {
        if (cancelled || !containerRef.current) return null;
        return twttr.widgets.createTweet(resolvedId, containerRef.current, {
          theme: "light",
          dnt: true,
          align: "center",
          conversation: "none",
        });
      })
      .then((el) => {
        if (cancelled) return;
        if (el) {
          setStatus("ready");
        } else {
          setStatus("error");
        }
      })
      .catch(() => {
        if (!cancelled) {
          setStatus("error");
        }
      });

    return () => {
      cancelled = true;
      if (container) {
        container.innerHTML = "";
      }
    };
  }, [resolvedId]);

  return (
    <div
      style={{
        overflowY: "auto",
        maxHeight: "65dvh",
        padding: "12px 16px 4px",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
      }}
    >
      {status === "loading" && (
        <p className="muted" style={{ margin: "24px 0", fontSize: 14 }}>
          Loading X video clip...
        </p>
      )}
      <div
        ref={containerRef}
        style={{
          width: "100%",
          maxWidth: 550,
          minHeight: status === "ready" ? 200 : 0,
        }}
      />
      {status === "error" && (
        <div style={{ padding: "20px 14px", textAlign: "center", maxWidth: 500 }}>
          {clipText && (
            <p style={{ margin: "0 0 10px", fontSize: 14, lineHeight: 1.45 }}>
              {handle ? `@${handle}: ` : ""}
              {clipText}
            </p>
          )}
          <p className="muted" style={{ margin: 0, fontSize: 13 }}>
            Unable to load the embedded X player (browser tracking protection or ad-blocker may block X embeds). Use the link below to watch directly on X.
          </p>
        </div>
      )}
    </div>
  );
}
