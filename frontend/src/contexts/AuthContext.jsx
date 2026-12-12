import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import apiClient, { setActivityHandler, setUnauthorizedHandler } from "../api/client";

const AuthContext = createContext(null);

// Respaldo mientras no se conozca el valor del servidor (Config.SESSION_TIMEOUT): el login y /api/auth/verify
// devuelven `session_timeout` en segundos y es el que manda.
const DEFAULT_SESSION_MS = 10 * 60 * 1000;
const WARNING_MS = 60 * 1000;
// Con el usuario activo se avisa al servidor como mucho una vez por minuto.
const PING_MS = 60 * 1000;
const USER_EVENTS = ["pointerdown", "keydown", "wheel", "scroll"];
const TOKEN_KEY = "datil_token";
const USER_KEY = "datil_user";
const TIMEOUT_KEY = "datil_session_timeout";

function storedSessionMs() {
  const seconds = Number(localStorage.getItem(TIMEOUT_KEY));
  return seconds > 0 ? seconds * 1000 : DEFAULT_SESSION_MS;
}

export function AuthProvider({ children }) {
  const [user, setUser] = useState(() => {
    try {
      const raw = localStorage.getItem(USER_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch {
      // Dato corrupto en el navegador: se trata como sesión cerrada en vez de dejar la página en blanco.
      return null;
    }
  });
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY));
  const [showWarning, setShowWarning] = useState(false);
  // Por qué se cerró la sesión sin que la persona lo pidiera (inactividad, cierre remoto...); lo muestra el login.
  const [sessionNotice, setSessionNotice] = useState("");

  const warningTimer = useRef(null);
  const logoutTimer = useRef(null);
  const sessionMs = useRef(storedSessionMs());

  const clearSession = useCallback((notice) => {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
    setToken(null);
    setUser(null);
    setShowWarning(false);
    setSessionNotice(typeof notice === "string" ? notice : "");
    clearTimeout(warningTimer.current);
    clearTimeout(logoutTimer.current);
  }, []);

  const logout = useCallback(async () => {
    try {
      await apiClient.post("/api/auth/logout");
    } catch {
      // Se cierra la sesion local sin importar si el servidor respondio.
    }
    clearSession();
  }, [clearSession]);

  const scheduleTimers = useCallback(() => {
    clearTimeout(warningTimer.current);
    clearTimeout(logoutTimer.current);
    setShowWarning(false);
    const warnMs = Math.min(WARNING_MS, Math.floor(sessionMs.current / 3));
    warningTimer.current = setTimeout(() => setShowWarning(true), sessionMs.current - warnMs);
    logoutTimer.current = setTimeout(() => clearSession("Tu sesión se cerró por inactividad."), sessionMs.current);
  }, [clearSession]);

  useEffect(() => {
    setActivityHandler(() => {
      if (localStorage.getItem(TOKEN_KEY)) {
        scheduleTimers();
      }
    });
    // Un 401 con sesión abierta es el servidor diciendo que ya no vale (inactividad, cierre remoto, cuenta suspendida).
    // Sin sesión (un login equivocado, o varias peticiones fallando a la vez) no hay nada que cerrar ni avisar.
    setUnauthorizedHandler((message) => {
      if (localStorage.getItem(TOKEN_KEY)) clearSession(message || "Tu sesión terminó. Inicia sesión de nuevo.");
    });
  }, [scheduleTimers, clearSession]);

  useEffect(() => {
    if (token) {
      scheduleTimers();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token]);

  // Los timers de arriba solo se reiniciaban con respuestas de la API, así que usar la pantalla sin llamarla
  // (cambiar de lapso en una gráfica, leer, hacer scroll) no contaba como actividad y la sesión se cerraba
  // a los 10 min. Un clic, tecla o scroll ahora mantiene viva la sesión; con el aviso de expiración abierto
  // no se extiende sola: hay que elegir "Seguir conectado".
  useEffect(() => {
    if (!token || showWarning) return;
    let lastPing = Date.now();
    const onUserActivity = () => {
      if (Date.now() - lastPing < PING_MS) return;
      lastPing = Date.now();
      apiClient.get("/api/auth/verify").catch(() => {}); // un 401 ya cierra la sesión desde el interceptor
    };
    const options = { capture: true, passive: true };
    USER_EVENTS.forEach((name) => window.addEventListener(name, onUserActivity, options));
    return () => USER_EVENTS.forEach((name) => window.removeEventListener(name, onUserActivity, options));
  }, [token, showWarning]);

  const startSession = useCallback((data) => {
    localStorage.setItem(TOKEN_KEY, data.token);
    localStorage.setItem(USER_KEY, JSON.stringify(data.user));
    if (data.session_timeout > 0) {
      localStorage.setItem(TIMEOUT_KEY, String(data.session_timeout));
      sessionMs.current = data.session_timeout * 1000;
    }
    setSessionNotice("");
    setToken(data.token);
    setUser(data.user);
  }, []);

  // Siempre devuelve { requires2fa: true, challenge, method, setup? }: la sesion solo se abre tras verificar el codigo.
  // `setup` (secreto y uri para el QR) viene solo cuando la cuenta aun no registra su app autenticadora.
  const login = useCallback(async (username, password) => {
    const { data } = await apiClient.post("/api/auth/login", { username, password });
    if (data.requires_2fa) {
      return {
        requires2fa: true,
        challenge: data.challenge,
        method: data.method,
        email: data.email,
        recoveryEmail: data.recovery_email,
        resendIn: data.resend_in,
        setup: data.setup,
        demoCode: data.demo_code,
      };
    }
    startSession(data);
    return { requires2fa: false };
  }, [startSession]);

  const verifyTwoFactor = useCallback(async (challenge, code) => {
    const { data } = await apiClient.post("/api/auth/2fa/verify", { challenge, code });
    startSession(data);
  }, [startSession]);

  const resendTwoFactor = useCallback(async (challenge) => {
    const { data } = await apiClient.post("/api/auth/2fa/resend", { challenge });
    return data;
  }, []);

  // Para quien perdió su app autenticadora (ya puso su contraseña): 1) se pide un código a su correo registrado,
  // 2) al validarlo el servidor devuelve un reto nuevo con el QR (setup) para registrar la app otra vez.
  const requestRecovery = useCallback(async (challenge) => {
    const { data } = await apiClient.post("/api/auth/2fa/recovery/request", { challenge });
    return data; // { challenge, email, resend_in, valid_minutes }
  }, []);

  const resendRecovery = useCallback(async (challenge) => {
    const { data } = await apiClient.post("/api/auth/2fa/recovery/resend", { challenge });
    return data;
  }, []);

  const verifyRecovery = useCallback(async (challenge, code) => {
    const { data } = await apiClient.post("/api/auth/2fa/recovery/verify", { challenge, code });
    return { requires2fa: true, challenge: data.challenge, method: data.method, setup: data.setup };
  }, []);

  const extendSession = useCallback(async () => {
    const { data } = await apiClient.get("/api/auth/verify");
    if (data.session_timeout > 0) {
      localStorage.setItem(TIMEOUT_KEY, String(data.session_timeout));
      sessionMs.current = data.session_timeout * 1000;
    }
    scheduleTimers();
  }, [scheduleTimers]);

  return (
    <AuthContext.Provider
      value={{
        user,
        token,
        isAuthenticated: Boolean(token),
        login,
        verifyTwoFactor,
        resendTwoFactor,
        requestRecovery,
        resendRecovery,
        verifyRecovery,
        logout,
        extendSession,
        showWarning,
        sessionNotice,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth debe usarse dentro de AuthProvider");
  return ctx;
}
