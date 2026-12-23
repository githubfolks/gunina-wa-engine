import React, { useState } from "react";
import { ActivityIndicator, Pressable, StyleSheet, Text, TextInput, View } from "react-native";

import { APP_CONFIG } from "../config/env";
import { useAuth } from "../context/AuthContext";

export const LoginScreen: React.FC = () => {
  const { login, primaryColor } = useAuth();
  const [tenantSlug, setTenantSlug] = useState(APP_CONFIG.tenantSlug);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleLogin = async () => {
    if (!tenantSlug.trim() || !email.trim() || !password) {
      setError("Please enter workspace slug, email, and password.");
      return;
    }
    setLoading(true);
    setError(null);
    try {
      await login(tenantSlug, email, password);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Login failed");
    } finally {
      setLoading(false);
    }
  };

  return (
    <View style={styles.container}>
      <Text style={styles.title}>ERP Companion Login</Text>
      <Text style={styles.subtitle}>Sign in with your organization account</Text>

      <TextInput
        style={styles.input}
        placeholder="Workspace Slug (e.g. sharma-dist)"
        autoCapitalize="none"
        value={tenantSlug}
        onChangeText={setTenantSlug}
      />
      <TextInput
        style={styles.input}
        placeholder="Email"
        autoCapitalize="none"
        keyboardType="email-address"
        value={email}
        onChangeText={setEmail}
      />
      <TextInput
        style={styles.input}
        placeholder="Password"
        secureTextEntry
        value={password}
        onChangeText={setPassword}
      />

      {error ? <Text style={styles.error}>{error}</Text> : null}

      <Pressable
        style={[styles.button, { backgroundColor: primaryColor }]}
        onPress={handleLogin}
        disabled={loading}
      >
        {loading ? (
          <ActivityIndicator color="#FFFFFF" />
        ) : (
          <Text style={styles.buttonText}>Sign In</Text>
        )}
      </Pressable>
    </View>
  );
};

const styles = StyleSheet.create({
  container: { flex: 1, justifyContent: "center", padding: 24, backgroundColor: "#F8FAFC" },
  title: { fontSize: 24, fontWeight: "700", color: "#0F172A", marginBottom: 4 },
  subtitle: { fontSize: 14, color: "#475569", marginBottom: 24 },
  input: {
    backgroundColor: "#FFFFFF",
    borderColor: "#CBD5E1",
    borderWidth: 1,
    borderRadius: 8,
    padding: 12,
    marginBottom: 12,
    fontSize: 15,
  },
  error: { color: "#DC2626", marginBottom: 12, fontSize: 14 },
  button: { borderRadius: 8, paddingVertical: 14, alignItems: "center" },
  buttonText: { color: "#FFFFFF", fontWeight: "600", fontSize: 16 },
});
