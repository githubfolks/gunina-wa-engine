import { StatusBar } from "expo-status-bar";
import React, { useState } from "react";
import { ActivityIndicator, Pressable, SafeAreaView, StyleSheet, Text, View } from "react-native";

import { AuthProvider, useAuth } from "./src/context/AuthContext";
import { ApprovalsScreen } from "./src/screens/ApprovalsScreen";
import { CustomersScreen } from "./src/screens/CustomersScreen";
import { InvoicesScreen } from "./src/screens/InvoicesScreen";
import { LoginScreen } from "./src/screens/LoginScreen";
import { OrdersScreen } from "./src/screens/OrdersScreen";
import { TasksScreen } from "./src/screens/TasksScreen";

type TabKey = "approvals" | "orders" | "tasks" | "customers" | "invoices";

const MainShell: React.FC = () => {
  const { restoring, user, branding, primaryColor, logout } = useAuth();
  const isApprover = user?.role === "admin" || user?.role === "manager";
  const isStaff = user?.role !== "dealer";
  const canSeeCustomers = isApprover || user?.role === "sales_rep";

  const [activeTab, setActiveTab] = useState<TabKey>(isApprover ? "approvals" : "orders");

  if (restoring) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" />
      </View>
    );
  }

  if (!user) {
    return <LoginScreen />;
  }

  const tabs: { key: TabKey; label: string; visible: boolean }[] = [
    { key: "approvals", label: "Approvals", visible: isApprover },
    { key: "orders", label: "Orders", visible: true },
    { key: "tasks", label: "Tasks", visible: isStaff },
    { key: "customers", label: "Customers", visible: canSeeCustomers },
    { key: "invoices", label: "Invoices", visible: true },
  ];

  return (
    <SafeAreaView style={styles.root}>
      <StatusBar style="light" />
      <View style={[styles.header, { backgroundColor: primaryColor }]}>
        <View>
          <Text style={styles.headerTitle}>
            {branding?.branding?.app_name || branding?.tenant_name || "ERP Companion"}
          </Text>
          <Text style={styles.headerSub}>
            {user.full_name} ({user.role})
          </Text>
        </View>
        <Pressable onPress={() => void logout()} style={styles.logoutBtn}>
          <Text style={styles.logoutText}>Sign Out</Text>
        </Pressable>
      </View>

      <View style={styles.body}>
        {activeTab === "approvals" && isApprover ? <ApprovalsScreen /> : null}
        {activeTab === "orders" ? <OrdersScreen /> : null}
        {activeTab === "tasks" && isStaff ? <TasksScreen /> : null}
        {activeTab === "customers" && canSeeCustomers ? <CustomersScreen /> : null}
        {activeTab === "invoices" ? <InvoicesScreen /> : null}
      </View>

      <View style={styles.tabBar}>
        {tabs
          .filter((t) => t.visible)
          .map((tab) => (
            <Pressable
              key={tab.key}
              style={styles.tab}
              onPress={() => setActiveTab(tab.key)}
            >
              <Text
                style={[
                  styles.tabText,
                  activeTab === tab.key ? { color: primaryColor, fontWeight: "700" } : null,
                ]}
              >
                {tab.label}
              </Text>
            </Pressable>
          ))}
      </View>
    </SafeAreaView>
  );
};

export default function App() {
  return (
    <AuthProvider>
      <MainShell />
    </AuthProvider>
  );
}

const styles = StyleSheet.create({
  root: { flex: 1, backgroundColor: "#F8FAFC" },
  center: { flex: 1, justifyContent: "center", alignItems: "center" },
  header: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    paddingHorizontal: 16,
    paddingVertical: 14,
  },
  headerTitle: { color: "#FFFFFF", fontSize: 18, fontWeight: "700" },
  headerSub: { color: "#E2E8F0", fontSize: 12 },
  logoutBtn: {
    backgroundColor: "rgba(255,255,255,0.2)",
    paddingHorizontal: 10,
    paddingVertical: 6,
    borderRadius: 6,
  },
  logoutText: { color: "#FFFFFF", fontSize: 12, fontWeight: "600" },
  body: { flex: 1 },
  tabBar: {
    flexDirection: "row",
    borderTopWidth: 1,
    borderTopColor: "#E2E8F0",
    backgroundColor: "#FFFFFF",
  },
  tab: { flex: 1, paddingVertical: 14, alignItems: "center" },
  tabText: { fontSize: 12, color: "#64748B" },
});
