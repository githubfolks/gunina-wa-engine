import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  Pressable,
  RefreshControl,
  StyleSheet,
  Text,
  View,
} from "react-native";

import { apiClient } from "../api/client";
import { useAuth } from "../context/AuthContext";
import type { TaskItem } from "../types/api";

export const TasksScreen: React.FC = () => {
  const { accessToken, user, primaryColor } = useAuth();
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadTasks = useCallback(async () => {
    if (!accessToken) return;
    setError(null);
    try {
      const data = await apiClient.listTasks(accessToken, { status: "open" });
      setTasks(data.filter((t) => t.task_type !== "credit_approval"));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load operational tasks");
    } finally {
      setLoading(false);
    }
  }, [accessToken]);

  useEffect(() => {
    void loadTasks();
  }, [loadTasks]);

  const markComplete = async (taskId: string) => {
    if (!accessToken) return;
    setError(null);
    const nextOrderStatus = user?.role === "delivery_rider" ? "delivered" : "dispatched";
    try {
      await apiClient.completeOperationalTask(accessToken, taskId, nextOrderStatus);
      await loadTasks();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update task");
    }
  };

  if (loading) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" />
      </View>
    );
  }

  return (
    <View style={styles.container}>
      {error ? <Text style={styles.error}>{error}</Text> : null}
      <FlatList
        data={tasks}
        keyExtractor={(item) => item.id}
        refreshControl={<RefreshControl refreshing={loading} onRefresh={loadTasks} />}
        ListEmptyComponent={<Text style={styles.empty}>No open dispatch or delivery tasks.</Text>}
        renderItem={({ item }) => (
          <View style={styles.card}>
            <Text style={styles.title}>{item.task_type.toUpperCase()}</Text>
            <Text style={styles.meta}>Order ID: {item.order_id}</Text>
            <Pressable
              style={[styles.btn, { backgroundColor: primaryColor }]}
              onPress={() => markComplete(item.id)}
            >
              <Text style={styles.btnText}>
                {user?.role === "delivery_rider" ? "Mark Delivered" : "Mark Dispatched"}
              </Text>
            </Pressable>
          </View>
        )}
      />
    </View>
  );
};

const styles = StyleSheet.create({
  container: { flex: 1, padding: 16, backgroundColor: "#F8FAFC" },
  center: { flex: 1, justifyContent: "center", alignItems: "center" },
  error: { color: "#DC2626", marginBottom: 12 },
  empty: { textAlign: "center", color: "#64748B", marginTop: 40, fontSize: 15 },
  card: {
    backgroundColor: "#FFFFFF",
    borderRadius: 10,
    padding: 16,
    marginBottom: 12,
    borderWidth: 1,
    borderColor: "#E2E8F0",
  },
  title: { fontSize: 15, fontWeight: "700", color: "#0F172A", marginBottom: 4 },
  meta: { fontSize: 13, color: "#475569", marginBottom: 12 },
  btn: { borderRadius: 8, paddingVertical: 10, alignItems: "center" },
  btnText: { color: "#FFFFFF", fontWeight: "600", fontSize: 14 },
});
