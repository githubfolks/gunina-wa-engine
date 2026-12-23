export default () => ({
  expo: {
    name: process.env.EXPO_PUBLIC_APP_DISPLAY_NAME || "ERP Companion",
    slug: process.env.EXPO_PUBLIC_TENANT_SLUG || "gunina-wa-companion",
    version: "0.1.0",
    orientation: "portrait",
    userInterfaceStyle: "automatic",
    plugins: ["expo-secure-store"],
    extra: {
      apiBaseUrl: process.env.EXPO_PUBLIC_API_BASE_URL || "http://localhost:8000/api/v1",
      tenantSlug: process.env.EXPO_PUBLIC_TENANT_SLUG || "",
      primaryColor: process.env.EXPO_PUBLIC_PRIMARY_COLOR || "#1D4ED8",
    },
  },
});
