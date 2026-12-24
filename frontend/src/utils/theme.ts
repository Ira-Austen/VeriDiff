import { computed, ref } from "vue";
import type { ThemePreference } from "../types/api";

const STORAGE_KEY = "veridiff-theme";

function readStoredPreference(): ThemePreference {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === "light" || raw === "dark" || raw === "system") return raw;
  } catch {
    // ignore storage errors in restricted environments
  }
  return "system";
}

function detectSystemDark(): boolean {
  if (typeof window === "undefined" || !window.matchMedia) return false;
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

const preference = ref<ThemePreference>(readStoredPreference());
const systemDark = ref<boolean>(detectSystemDark());
let initialized = false;

function applyDomTheme(): void {
  if (typeof document === "undefined") return;
  const resolved =
    preference.value === "dark" || (preference.value === "system" && systemDark.value)
      ? "dark"
      : "light";
  document.documentElement.setAttribute("data-theme", resolved);
  document.documentElement.setAttribute("data-theme-pref", preference.value);
}

export function initTheme(): void {
  if (initialized) return;
  initialized = true;
  applyDomTheme();
  if (typeof window !== "undefined" && window.matchMedia) {
    const mql = window.matchMedia("(prefers-color-scheme: dark)");
    const listener = (e: MediaQueryListEvent) => {
      systemDark.value = e.matches;
      applyDomTheme();
    };
    if (typeof mql.addEventListener === "function") {
      mql.addEventListener("change", listener);
    } else if (typeof mql.addListener === "function") {
      mql.addListener(listener);
    }
  }
}

export function useTheme() {
  initTheme();

  const resolvedTheme = computed<"light" | "dark">(() =>
    preference.value === "dark" || (preference.value === "system" && systemDark.value)
      ? "dark"
      : "light"
  );

  function setTheme(next: ThemePreference): void {
    preference.value = next;
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // ignore storage errors
    }
    applyDomTheme();
  }

  return {
    preference,
    resolvedTheme,
    setTheme,
  };
}
