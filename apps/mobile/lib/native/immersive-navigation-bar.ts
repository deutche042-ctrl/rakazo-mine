import { useEffect } from "react";
import { Platform } from "react-native";

/**
 * Keeps Android's navigation bar (the three on-screen buttons) out of the app.
 *
 * The app draws edge to edge, so leaving the bar visible takes a strip off the bottom of every
 * screen. Hiding it gives that strip back; a swipe from the edge still reveals it, and it hides
 * itself again once the app is left alone, so nothing stays on screen.
 *
 * iOS has no such bar, so this does nothing there.
 */
export function useImmersiveNavigationBar(): void {
  useEffect(() => {
    if (Platform.OS !== "android") return;
    let cancelled = false;
    void import("expo-navigation-bar")
      .then(async (NavigationBar) => {
        if (cancelled) return;
        // A swipe reveals the bar over the app and it hides again; the app never resizes for it.
        await NavigationBar.setBehaviorAsync("overlay-swipe").catch(() => undefined);
        await NavigationBar.setVisibilityAsync("hidden").catch(() => undefined);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);
}
