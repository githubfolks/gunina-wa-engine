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

export const ApprovalsScreen: React.FC = () => {
  const { accessToken } = useAuth();
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [actingId, setActingId] = useState<string | null>(null);

  const loadTasks = useCallback(async () => {
    if (!accessToken) return;
    setError(null);
    try {
      const data = await apiClient.listTasks(accessToken, {
        task_type: "credit_approval",
        status: "open",
      });
      setTasks(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load approval tasks");
    } finally {
      setLoading(false);
    }
  }, [accessToken]);

  useEffect(() => {
    void loadTasks();
  }, [loadTasks]);

  const handleDecision = async (taskId: string, decision: "approve" | "reject") => {
    if (!accessToken) return;
    setActingId(taskId);
    setError(null);
    try {
      if (decision === "approve") {
        await apiClient.approveCreditTask(accessToken, taskId);
      } else {
        await apiClient.rejectCreditTask(accessToken, taskId);
      }
      await loadTasks();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Action failed");
    } finally {
      setActingId(null);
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
        ListEmptyComponent={
          <Text style={styles.empty}>No pending credit-limit approval tasks.</Text>
        }
        renderItem={({ item }) => (
          <View style={styles.card}>
            <Text style={styles.cardTitle}>Credit Approval Required</Text>
            <Text style={styles.cardMeta}>Order ID: {item.order_id}</Text>
            {item.notes ? <Text style={styles.cardNotes}>{item.notes}</Text> : null}
            <View style={styles.actions}>
              <Pressable
                style={[styles.btn, styles.approveBtn]}
                disabled={actingId === item.id}
                onPress={() => handleDecision(item.id, "approve")}
              >
                <Text style={styles.btnText}>Approve & Queue Tally</Text>
              </Pressable>
              <Pressable
                style={[styles.btn, styles.rejectBtn]}
                disabled={actingId === item.id}
                onPress={() => handleDecision(item.id, "reject")}
              >
                <Text style={styles.btnText}>Reject</Text>
              </Pressable>
            </View>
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
  cardTitle: { fontSize: 16, fontWeight: "700", color: "#991B1B", marginBottom: 4 },
  cardMeta: { fontSize: 13, color: "#475569", marginBottom: 6 },
  cardNotes: { fontSize: 14, color: "#0F172A", marginBottom: 12 },
  actions: { flexDirection: "row", gap: 10 },
  btn: { flex: 1, paddingVertical: 10, borderRadius: 8, alignItems: "center" },
  approveBtn: { backgroundColor: "#15803D" },
  rejectBtn: { backgroundColor: "#DC2626" },
  btnText: { color: "#FFFFFF", fontWeight: "600", fontSize: 13 },
});
