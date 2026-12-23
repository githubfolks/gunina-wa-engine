import Constants from "expo-constants";

interface AppExtraConfig {
  apiBaseUrl: string;
  tenantSlug: string;
  primaryColor: string;
}

const extra = (Constants.expoConfig?.extra ?? {}) as Partial<AppExtraConfig>;

export const APP_CONFIG: AppExtraConfig = {
  apiBaseUrl: (extra.apiBaseUrl || "http://localhost:8000/api/v1").replace(/\/$/, ""),
  tenantSlug: extra.tenantSlug || "",
  primaryColor: extra.primaryColor || "#1D4ED8",
};
