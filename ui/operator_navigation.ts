const navigation = document.querySelector<HTMLDetailsElement>(".operator-navigation")!;

try {
  const preference = "cueporchWorkspaceNavigation";
  navigation.open = localStorage.getItem(preference) !== "collapsed";
  function savePreference(): void {
    localStorage.setItem(preference, navigation.open ? "expanded" : "collapsed");
  }
  navigation.addEventListener("toggle", savePreference);
  // A navigation can unload the document before the queued toggle event fires.
  window.addEventListener("pagehide", savePreference);
} catch {
  // The native disclosure still works when storage is blocked.
}

export {};
