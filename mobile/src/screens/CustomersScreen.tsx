import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  Linking,
  Modal,
  Pressable,
  RefreshControl,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native";

import { apiClient } from "../api/client";
import { useAuth } from "../context/AuthContext";
import {
  type CustomerFilter,
  filterCustomers,
  formatRupees,
  repLabel,
} from "../customers/customerList";
import { telUrl } from "../tasks/nextStep";
import type { CustomerLedger, SalesRepOption } from "../types/api";

/** Customers with their Tally balance and sales rep. Admins and managers can reassign the
 * rep; sales reps see the list and can narrow it to their own customers. */
export const CustomersScreen: React.FC = () => {
  const { withAuth, primaryColor, user } = useAuth();
  const isApprover = user?.role === "admin" || user?.role === "manager";
  const myId = user?.id ?? null;

  const [customers, setCustomers] = useState<CustomerLedger[]>([]);
  const [reps, setReps] = useState<SalesRepOption[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<CustomerFilter>(isApprover ? "all" : "mine");
  const [editing, setEditing] = useState<CustomerLedger | null>(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [list, repList] = await Promise.all([
        withAuth((token) => apiClient.listCustomers(token)),
        isApprover
          ? withAuth((token) => apiClient.listSalesReps(token))
          : Promise.resolve<SalesRepOption[]>([]),
      ]);
      setCustomers(list);
      setReps(repList);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load customers");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, [withAuth, isApprover]);

  useEffect(() => {
    void load();
  }, [load]);

  const shown = useMemo(
    () => filterCustomers(customers, query, filter, myId),
    [customers, query, filter, myId]
  );

  const assign = useCallback(
    async (customer: CustomerLedger, repId: string | null) => {
      if (repId === (customer.assigned_sales_rep_id ?? null)) {
        setEditing(null);
        return;
      }
      setSaving(true);
      setError(null);
      try {
        const updated = await withAuth((token) =>
          apiClient.assignSalesRep(token, customer.id, repId)
        );
        setCustomers((prev) => prev.map((c) => (c.id === updated.id ? updated : c)));
        setEditing(null);
      } catch (err) {
        setError(err instanceof Error ? err.message : "Could not assign the sales rep");
        setEditing(null);
      } finally {
        setSaving(false);
      }
    },
    [withAuth]
  );

  if (loading) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" />
      </View>
    );
  }

  const filters: { key: CustomerFilter; label: string }[] = [
    { key: "all", label: "All" },
    ...(isApprover ? [] : [{ key: "mine" as const, label: "Mine" }]),
    { key: "unassigned", label: "Not assigned" },
  ];

  return (
    <View style={styles.container}>
      <TextInput
        style={styles.search}
        placeholder="Search name, ledger or phone"
        value={query}
        onChangeText={setQuery}
        autoCorrect={false}
        clearButtonMode="while-editing"
      />
      <View style={styles.filters}>
        {filters.map((f) => (
          <Pressable
            key={f.key}
            onPress={() => setFilter(f.key)}
            style={[
              styles.chip,
              filter === f.key ? { backgroundColor: primaryColor, borderColor: primaryColor } : null,
            ]}
          >
            <Text style={[styles.chipText, filter === f.key ? styles.chipTextActive : null]}>
              {f.label}
            </Text>
          </Pressable>
        ))}
        <Text style={styles.count}>{shown.length}</Text>
      </View>
      {error ? <Text style={styles.error}>{error}</Text> : null}

      <FlatList
        data={shown}
        keyExtractor={(item) => item.id}
        keyboardShouldPersistTaps="handled"
        refreshControl={
          <RefreshControl
            refreshing={refreshing}
            onRefresh={() => {
              setRefreshing(true);
              void load();
            }}
          />
        }
        ListEmptyComponent={
          <Text style={styles.empty}>
            {customers.length === 0
              ? "No customers yet. They appear after the Tally sync."
              : filter === "mine" && !query
                ? "No customers are assigned to you."
                : "No matches."}
          </Text>
        }
        renderItem={({ item }) => (
          <View style={[styles.card, item.is_active ? null : styles.cardInactive]}>
            <View style={styles.titleRow}>
              <Text style={styles.title}>{item.name}</Text>
              {item.is_active ? null : <Text style={styles.badge}>Not in Tally</Text>}
            </View>
            {item.tally_ledger_name && item.tally_ledger_name !== item.name ? (
              <Text style={styles.meta}>Ledger: {item.tally_ledger_name}</Text>
            ) : null}
            <Text style={styles.meta}>
              Balance: {formatRupees(item.ledger_balance)} | Limit:{" "}
              {formatRupees(item.credit_limit)}
            </Text>
            <Text style={styles.meta}>
              Rep: {repLabel(item.assigned_sales_rep_id, reps, myId)}
            </Text>
            <View style={styles.actions}>
              {item.whatsapp_phone ? (
                <Pressable
                  style={[styles.btnOutline, { borderColor: primaryColor }]}
                  onPress={() => void Linking.openURL(telUrl(item.whatsapp_phone as string))}
                >
                  <Text style={[styles.btnOutlineText, { color: primaryColor }]}>
                    Call {item.whatsapp_phone}
                  </Text>
                </Pressable>
              ) : (
                <Text style={styles.noPhone}>No WhatsApp number</Text>
              )}
              {isApprover ? (
                <Pressable
                  style={[styles.btn, { backgroundColor: primaryColor }]}
                  onPress={() => setEditing(item)}
                >
                  <Text style={styles.btnText}>Change Rep</Text>
                </Pressable>
              ) : null}
            </View>
          </View>
        )}
      />

      <Modal
        visible={editing !== null}
        transparent
        animationType="slide"
        onRequestClose={() => (saving ? undefined : setEditing(null))}
      >
        <View style={styles.backdrop}>
          <View style={styles.sheet}>
            <Text style={styles.sheetTitle}>Sales rep for {editing?.name}</Text>
            <Text style={styles.sheetHint}>
              Their open dispatch and escalation tasks move to the new rep.
            </Text>
            <ScrollView style={styles.sheetList}>
              {[{ id: null, full_name: "Not assigned" }, ...reps].map((rep) => {
                const current = (editing?.assigned_sales_rep_id ?? null) === rep.id;
                return (
                  <Pressable
                    key={rep.id ?? "none"}
                    disabled={saving}
                    style={styles.option}
                    onPress={() => editing && void assign(editing, rep.id)}
                  >
                    <Text style={[styles.optionText, current ? { color: primaryColor } : null]}>
                      {rep.full_name}
                      {current ? "  (current)" : ""}
                    </Text>
                  </Pressable>
                );
              })}
              {reps.length === 0 ? (
                <Text style={styles.sheetHint}>
                  No active sales reps. Add them in the admin console under Users.
                </Text>
              ) : null}
            </ScrollView>
            {saving ? <ActivityIndicator style={styles.saving} /> : null}
            <Pressable
              disabled={saving}
              style={styles.cancel}
              onPress={() => setEditing(null)}
            >
              <Text style={styles.cancelText}>Cancel</Text>
            </Pressable>
          </View>
        </View>
      </Modal>
    </View>
  );
};

const styles = StyleSheet.create({
  container: { flex: 1, padding: 16, backgroundColor: "#F8FAFC" },
  center: { flex: 1, justifyContent: "center", alignItems: "center" },
  search: {
    backgroundColor: "#FFFFFF",
    borderWidth: 1,
    borderColor: "#CBD5E1",
    borderRadius: 8,
    paddingHorizontal: 12,
    paddingVertical: 10,
    fontSize: 15,
    marginBottom: 10,
  },
  filters: { flexDirection: "row", alignItems: "center", marginBottom: 12 },
  chip: {
    borderWidth: 1,
    borderColor: "#CBD5E1",
    borderRadius: 16,
    paddingHorizontal: 12,
    paddingVertical: 6,
    marginRight: 8,
    backgroundColor: "#FFFFFF",
  },
  chipText: { fontSize: 13, color: "#334155" },
  chipTextActive: { color: "#FFFFFF", fontWeight: "600" },
  count: { marginLeft: "auto", fontSize: 13, color: "#64748B" },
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
  cardInactive: { opacity: 0.6 },
  titleRow: { flexDirection: "row", alignItems: "center", marginBottom: 4 },
  title: { fontSize: 15, fontWeight: "700", color: "#0F172A", flexShrink: 1 },
  badge: {
    marginLeft: 8,
    fontSize: 11,
    color: "#B45309",
    backgroundColor: "#FEF3C7",
    paddingHorizontal: 6,
    paddingVertical: 2,
    borderRadius: 4,
  },
  meta: { fontSize: 13, color: "#475569", marginBottom: 2 },
  actions: { flexDirection: "row", marginTop: 10, gap: 8 },
  btn: { flex: 1, borderRadius: 8, paddingVertical: 10, alignItems: "center" },
  btnText: { color: "#FFFFFF", fontWeight: "600", fontSize: 14 },
  btnOutline: {
    flex: 1,
    borderRadius: 8,
    borderWidth: 1,
    paddingVertical: 10,
    alignItems: "center",
  },
  btnOutlineText: { fontWeight: "600", fontSize: 13 },
  noPhone: { flex: 1, fontSize: 13, color: "#94A3B8", fontStyle: "italic", alignSelf: "center" },
  backdrop: { flex: 1, backgroundColor: "rgba(15,23,42,0.4)", justifyContent: "flex-end" },
  sheet: {
    backgroundColor: "#FFFFFF",
    borderTopLeftRadius: 16,
    borderTopRightRadius: 16,
    padding: 20,
    maxHeight: "75%",
  },
  sheetTitle: { fontSize: 16, fontWeight: "700", color: "#0F172A", marginBottom: 4 },
  sheetHint: { fontSize: 13, color: "#64748B", marginBottom: 12 },
  sheetList: { flexGrow: 0 },
  option: { paddingVertical: 14, borderBottomWidth: 1, borderBottomColor: "#F1F5F9" },
  optionText: { fontSize: 15, color: "#0F172A" },
  saving: { marginTop: 12 },
  cancel: { marginTop: 12, paddingVertical: 12, alignItems: "center" },
  cancelText: { fontSize: 15, color: "#64748B", fontWeight: "600" },
});
