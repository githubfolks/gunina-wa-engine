export default () => ({
  expo: {
    name: process.env.EXPO_PUBLIC_APP_DISPLAY_NAME || "ERP Companion",
    slug: process.env.EXPO_PUBLIC_TENANT_SLUG || "gunina-wa-companion",
    version: "0.1.0",
    orientation: "portrait",
    userInterfaceStyle: "automatic",
    // White-label builds set these per client; EAS needs them to build and to send pushes.
    owner: process.env.EXPO_OWNER || undefined,
    ios: {
      bundleIdentifier: process.env.EXPO_PUBLIC_IOS_BUNDLE_ID || "in.gunina.companion",
      supportsTablet: false,
    },
    android: {
      package: process.env.EXPO_PUBLIC_ANDROID_PACKAGE || "in.gunina.companion",
      // Firebase config for FCM push (download from the Firebase console; not committed).
      googleServicesFile: process.env.GOOGLE_SERVICES_JSON || undefined,
    },
    plugins: ["expo-secure-store", "expo-notifications"],
    extra: {
      apiBaseUrl: process.env.EXPO_PUBLIC_API_BASE_URL || "http://localhost:8000/api/v1",
      tenantSlug: process.env.EXPO_PUBLIC_TENANT_SLUG || "",
      primaryColor: process.env.EXPO_PUBLIC_PRIMARY_COLOR || "#1D4ED8",
      // Needed for push tokens; without it the app runs with notifications disabled.
      eas: process.env.EXPO_PUBLIC_EAS_PROJECT_ID
        ? { projectId: process.env.EXPO_PUBLIC_EAS_PROJECT_ID }
        : undefined,
    },
  },
});
