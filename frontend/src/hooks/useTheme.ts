import { useLayoutEffect, useState } from "react";

type Theme = "light" | "dark";

function readTheme(): Theme {
  const stored = localStorage.getItem("wx-theme");
  if (stored === "light" || stored === "dark") return stored;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function useTheme() {
  const [theme, setTheme] = useState<Theme>(() =>
    typeof window === "undefined" ? "light" : readTheme(),
  );

  useLayoutEffect(() => {
    const root = document.documentElement;
    const suppression = document.createElement("style");
    suppression.textContent = "*, *::before, *::after { transition: none !important; }";
    document.head.appendChild(suppression);
    root.classList.toggle("dark", theme === "dark");
    void getComputedStyle(document.body).opacity;
    const frame = requestAnimationFrame(() => suppression.remove());
    localStorage.setItem("wx-theme", theme);
    return () => {
      cancelAnimationFrame(frame);
      suppression.remove();
    };
  }, [theme]);

  const toggle = () => setTheme((t) => (t === "dark" ? "light" : "dark"));

  return { theme, toggle };
}
