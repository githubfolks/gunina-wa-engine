import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  Linking,
  Pressable,
  RefreshControl,
  StyleSheet,
  Text,
  View,
} from "react-native";

import { apiClient } from "../api/client";
import { useAuth } from "../context/AuthContext";
import { nextFulfilmentStep, stepLabel, telUrl } from "../tasks/nextStep";
import type { TaskItem } from "../types/api";

export const TasksScreen: React.FC = () => {
  const { withAuth, user, primaryColor } = useAuth();
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Dispatch and escalation tasks are worked by sales reps (and supervisors).
  const canAct = user?.role !== "delivery_rider";
  // Registration tasks (a new shop asking to order) are for managers and admins.
  const isSupervisor = user?.role === "admin" || user?.role === "manager";

  const loadTasks = useCallback(async () => {
    setError(null);
    try {
      const data = await withAuth((token) => apiClient.listTasks(token, { status: "open" }));
      setTasks(data.filter((t) => t.task_type !== "credit_approval"));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load operational tasks");
    } finally {
      setLoading(false);
    }
  }, [withAuth]);

  useEffect(() => {
    void loadTasks();
  }, [loadTasks]);

  const run = async (taskId: string, action: (token: string) => Promise<unknown>) => {
    setError(null);
    setBusyId(taskId);
    try {
      await withAuth(action);
      await loadTasks();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update task");
    } finally {
      setBusyId(null);
    }
  };

  if (loading) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" />
      </View>
    );
  }

  const renderTask = ({ item }: { item: TaskItem }) => {
    const isEscalation = item.task_type === "escalation";
    const isRegistration = item.task_type === "registration";
    const hasNotes = isEscalation || isRegistration;
    const step = hasNotes ? null : nextFulfilmentStep(item.order_status);
    const busy = busyId === item.id;
    return (
      <View style={styles.card}>
        <Text style={styles.title}>
          {isRegistration
            ? "NEW CUSTOMER WANTS TO ORDER"
            : isEscalation
              ? "CUSTOMER NEEDS HELP"
              : `DISPATCH ${item.order_reference ?? ""}`}
        </Text>
        {item.customer_name ? <Text style={styles.meta}>{item.customer_name}</Text> : null}
        {!hasNotes && item.order_status ? (
          <Text style={styles.meta}>Status: {item.order_status.replace(/_/g, " ")}</Text>
        ) : null}
        {hasNotes && item.notes ? (
          <Text style={styles.notes} numberOfLines={6}>
            {item.notes}
          </Text>
        ) : null}

        <View style={styles.actions}>
          {item.customer_phone ? (
            <Pressable
              style={[styles.btn, styles.secondary]}
              onPress={() => void Linking.openURL(telUrl(item.customer_phone as string))}
            >
              <Text style={[styles.btnText, { color: primaryColor }]}>Call</Text>
            </Pressable>
          ) : null}
          {canAct && step ? (
            <Pressable
              style={[styles.btn, { backgroundColor: primaryColor }, busy && styles.disabled]}
              disabled={busy}
              onPress={() =>
                run(item.id, (token) => apiClient.advanceFulfilment(token, item.id, step))
              }
            >
              <Text style={styles.btnText}>{stepLabel(step)}</Text>
            </Pressable>
          ) : null}
          {isSupervisor && isRegistration ? (
            <Pressable
              style={[styles.btn, { backgroundColor: primaryColor }, busy && styles.disabled]}
              disabled={busy}
              onPress={() =>
                run(item.id, (token) =>
                  apiClient.resolveEscalation(
                    token,
                    item.id,
                    `${item.notes ?? ""}\nLedger created in Tally by ${user?.full_name}`.trim()
                  )
                )
              }
            >
              <Text style={styles.btnText}>Ledger Created</Text>
            </Pressable>
          ) : null}
          {canAct && isEscalation ? (
            <Pressable
              style={[styles.btn, { backgroundColor: primaryColor }, busy && styles.disabled]}
              disabled={busy}
              onPress={() =>
                run(item.id, (token) =>
                  apiClient.resolveEscalation(token, item.id, `Resolved by ${user?.full_name}`)
                )
              }
            >
              <Text style={styles.btnText}>Mark Resolved</Text>
            </Pressable>
          ) : null}
        </View>
      </View>
    );
  };

  return (
    <View style={styles.container}>
      {error ? <Text style={styles.error}>{error}</Text> : null}
      <FlatList
        data={tasks}
        keyExtractor={(item) => item.id}
        refreshControl={<RefreshControl refreshing={loading} onRefresh={loadTasks} />}
        ListEmptyComponent={<Text style={styles.empty}>No open tasks.</Text>}
        renderItem={renderTask}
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
  meta: { fontSize: 13, color: "#475569", marginBottom: 4 },
  notes: { fontSize: 13, color: "#334155", marginTop: 4, marginBottom: 4 },
  actions: { flexDirection: "row", gap: 8, marginTop: 8 },
  btn: { flex: 1, borderRadius: 8, paddingVertical: 10, alignItems: "center" },
  secondary: { borderWidth: 1, borderColor: "#CBD5E1", backgroundColor: "#FFFFFF" },
  disabled: { opacity: 0.5 },
  btnText: { color: "#FFFFFF", fontWeight: "600", fontSize: 14 },
});
