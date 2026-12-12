import { useEffect, useState } from "react";
import { useAuth } from "../contexts/AuthContext";
import { apiError } from "../utils/errors";
import Logo from "./Logo";

// Cuentas demo: ven lo mismo que su cuenta principal pero no pueden cambiar nada (database/schema/R__cuentas_demo.sql).
const DEMO_PASSWORD = "demo";
const DEMO_CODE = "000000";
const DEMO_ACCOUNTS = [
  { role: "Administrador", username: "demo-admin", about: "Usuarios, puestos y permisos del sistema." },
  { role: "Consultor", username: "demo-consultor", about: "Sus clientes, su riesgo y los avisos que les manda." },
  { role: "Usuario", username: "demo-usuario", about: "Su cartera, sus riesgos y los avisos de su consultor." },
];

export default function LoginForm({ enfocar = true, mostrarDemo = true }) {
  const { login, verifyTwoFactor, resendTwoFactor, requestRecovery, resendRecovery, verifyRecovery, sessionNotice } = useAuth();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [info, setInfo] = useState("");
  const [loading, setLoading] = useState(false);
  const [verPass, setVerPass] = useState(false);
  const [reto, setReto] = useState(null); // { challenge, method, email } cuando falta el segundo paso
  const [code, setCode] = useState("");
  const [espera, setEspera] = useState(0); // segundos para poder pedir otro código por correo
  const [qr, setQr] = useState(""); // imagen del QR (solo cuando la cuenta aún no registra su app)
  const [recup, setRecup] = useState(null); // { challenge, email } mientras se valida el código enviado al correo de recuperación

  useEffect(() => {
    const uri = reto?.setup?.uri;
    if (!uri) return;
    let vigente = true;
    import("qrcode")
      .then((m) => (m.default ?? m).toDataURL(uri, { width: 220, margin: 1 }))
      .then((url) => vigente && setQr(url))
      .catch(() => vigente && setQr(""));
    return () => {
      vigente = false;
    };
  }, [reto]);

  useEffect(() => {
    if (espera <= 0) return;
    const t = setTimeout(() => setEspera((s) => s - 1), 1000);
    return () => clearTimeout(t);
  }, [espera]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      const res = await login(username, password);
      if (res.requires2fa) {
        setReto(res);
        setCode(res.method === "demo" ? res.demoCode ?? DEMO_CODE : "");
        setEspera(res.resendIn ?? 0);
        setPassword("");
      }
    } catch (err) {
      setError(apiError(err, "No se pudo iniciar sesión."));
    } finally {
      setLoading(false);
    }
  };

  const volver = () => {
    setReto(null);
    setRecup(null);
    setQr("");
    setCode("");
    setError("");
    setInfo("");
  };

  const handleVerify = async (e) => {
    e.preventDefault();
    setError("");
    setInfo("");
    setLoading(true);
    try {
      await verifyTwoFactor(reto.challenge, code);
    } catch (err) {
      const data = err.response?.data;
      setError(apiError(err, "No se pudo verificar el código."));
      // Reto vencido o cuenta bloqueada: se regresa al primer paso conservando el mensaje.
      if (data?.restart || err.response?.status === 429) setReto(null);
      setCode("");
    } finally {
      setLoading(false);
    }
  };

  // ¿Perdiste tu autenticador? Se manda un código al correo registrado; el QR nuevo solo aparece al validarlo.
  const pedirRecuperacion = async () => {
    setError("");
    setInfo("");
    setLoading(true);
    try {
      const data = await requestRecovery(reto.challenge);
      setRecup({ challenge: data.challenge, email: data.email });
      setEspera(data.resend_in ?? 30);
      setCode("");
    } catch (err) {
      setError(apiError(err, "No se pudo enviar el código a tu correo."));
      if (err.response?.data?.restart || err.response?.status === 429) setReto(null);
    } finally {
      setLoading(false);
    }
  };

  const verificarRecuperacion = async (e) => {
    e.preventDefault();
    setError("");
    setInfo("");
    setLoading(true);
    try {
      const nuevo = await verifyRecovery(recup.challenge, code);
      setQr("");
      setRecup(null);
      setReto(nuevo);
      setCode("");
    } catch (err) {
      setError(apiError(err, "No se pudo verificar el código."));
      if (err.response?.data?.restart || err.response?.status === 429) {
        setRecup(null);
        setReto(null);
      }
      setCode("");
    } finally {
      setLoading(false);
    }
  };

  const reenviarRecuperacion = async () => {
    setError("");
    setInfo("");
    try {
      const data = await resendRecovery(recup.challenge);
      setEspera(data.resend_in ?? 30);
      setInfo("Te enviamos un código nuevo.");
    } catch (err) {
      setError(apiError(err, "No se pudo reenviar el código."));
      const wait = err.response?.data?.retry_after;
      if (wait) setEspera(wait);
    }
  };

  const reenviar = async () => {
    setError("");
    setInfo("");
    try {
      const data = await resendTwoFactor(reto.challenge);
      setEspera(data.resend_in ?? 30);
      setInfo("Te enviamos un código nuevo.");
    } catch (err) {
      setError(apiError(err, "No se pudo reenviar el código."));
      const wait = err.response?.data?.retry_after;
      if (wait) setEspera(wait);
    }
  };

  if (recup) {
    return (
      <div className="datil-login-page">
        <form className="datil-login-card" onSubmit={verificarRecuperacion}>
          <div className="datil-brand datil-brand-center">
            <Logo />
            <h1>Datil Solutions</h1>
          </div>
          <h2 className="datil-login-title">Recupera tu acceso</h2>
          <p>
            Enviamos un código de 6 dígitos a {recup.email}. Al validarlo, tu app autenticadora anterior dejará de funcionar y verás aquí un QR
            nuevo para registrar otra.
          </p>
          <label>
            Código del correo
            <input
              value={code}
              onChange={(e) => setCode(e.target.value)}
              autoFocus
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={8}
              placeholder="123456"
              className="datil-code-input"
            />
          </label>
          {info && <p role="status">{info}</p>}
          {error && <p className="datil-error" role="alert">{error}</p>}
          <button className="datil-btn datil-btn-primary" type="submit" disabled={loading || !code.trim()}>
            {loading ? "Verificando..." : "Verificar código"}
          </button>
          <button type="button" className="datil-btn datil-btn-secondary" onClick={reenviarRecuperacion} disabled={espera > 0}>
            {espera > 0 ? `Reenviar código (${espera} s)` : "Reenviar código"}
          </button>
          <p className="datil-muted">El código vence en 10 minutos y solo sirve una vez. Si no llega, revisa tu carpeta de spam.</p>
          <button type="button" className="datil-link" onClick={volver}>
            Volver
          </button>
        </form>
      </div>
    );
  }

  if (reto) {
    const porCorreo = reto.method === "correo";
    const demo = reto.method === "demo";
    return (
      <div className="datil-login-page">
        <form className="datil-login-card" onSubmit={handleVerify}>
          <div className="datil-brand datil-brand-center">
            <Logo />
            <h1>Datil Solutions</h1>
          </div>
          <h2 className="datil-login-title">Verificación en dos pasos</h2>
          {reto.setup ? (
            <>
              <p>Escanea este código QR con tu app autenticadora (Google Authenticator, Microsoft Authenticator, Authy...) y escribe el código de 6 dígitos que te muestre.</p>
              {qr && <img className="datil-qr" src={qr} alt="Código QR para tu app autenticadora" width={220} height={220} />}
              <p className="datil-muted">
                ¿No puedes escanear? Escribe esta clave en la app: <code className="datil-secret">{reto.setup.secret}</code>
              </p>
            </>
          ) : (
            <p>
              {demo
                ? `Cuenta demo: su código de dos pasos siempre es ${reto.demoCode ?? DEMO_CODE}. Lo que cambies se borra al salir.`
                : porCorreo
                  ? `Escribe el código de 6 dígitos que enviamos a ${reto.email}.`
                  : "Escribe el código de 6 dígitos de tu app autenticadora."}
            </p>
          )}
          <label>
            Código
            <input
              value={code}
              onChange={(e) => setCode(e.target.value)}
              autoFocus
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={8}
              placeholder="123456"
              className="datil-code-input"
            />
          </label>
          {info && <p role="status">{info}</p>}
          {error && <p className="datil-error" role="alert">{error}</p>}
          <button className="datil-btn datil-btn-primary" type="submit" disabled={loading || !code.trim()}>
            {loading ? "Verificando..." : "Verificar"}
          </button>
          {porCorreo && (
            <button type="button" className="datil-btn datil-btn-secondary" onClick={reenviar} disabled={espera > 0}>
              {espera > 0 ? `Reenviar código (${espera} s)` : "Reenviar código"}
            </button>
          )}
          {!reto.setup && !porCorreo && !demo && (
            <div className="datil-field-block">
              {reto.recoveryEmail ? (
                <>
                  <button type="button" className="datil-link" onClick={pedirRecuperacion} disabled={loading}>
                    ¿Perdiste acceso a tu autenticador?
                  </button>
                  <p className="datil-muted">Te enviaremos un código a {reto.recoveryEmail} para registrar una app nueva.</p>
                </>
              ) : (
                <p className="datil-muted">
                  ¿Perdiste acceso a tu autenticador? Tu cuenta no tiene un correo de recuperación; pide a un administrador que reinicie tu verificación.
                </p>
              )}
            </div>
          )}
          <button type="button" className="datil-link" onClick={volver}>
            Volver
          </button>
        </form>
      </div>
    );
  }

  return (
    <div className="datil-login-page">
      <form className="datil-login-card" onSubmit={handleSubmit}>
        <div className="datil-brand datil-brand-center">
          <Logo />
          <h1>Datil Solutions</h1>
        </div>
        <h2 className="datil-login-title">Inicia sesión</h2>
        {sessionNotice && <p className="datil-notice" role="status">{sessionNotice}</p>}
        <label>
          Usuario
          <input value={username} onChange={(e) => setUsername(e.target.value)} autoFocus={enfocar} placeholder="Tu usuario" autoComplete="username" />
        </label>
        <label>
          Contraseña
          <span className="datil-pass">
            <input type={verPass ? "text" : "password"} value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" />
            <button type="button" className="datil-pass-ojo" onClick={() => setVerPass((v) => !v)} aria-label={verPass ? "Ocultar contraseña" : "Mostrar contraseña"} aria-pressed={verPass}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12Z" />
                <circle cx="12" cy="12" r="3" />
                {!verPass && <path d="M4 4l16 16" />}
              </svg>
            </button>
          </span>
        </label>
        {error && <p className="datil-error" role="alert">{error}</p>}
        <button className="datil-btn datil-btn-primary" type="submit" disabled={loading || !username || !password}>
          {loading ? "Ingresando..." : "Iniciar sesión"}
        </button>
        {mostrarDemo && (
          <div className="datil-demo-hint">
            <p>
              Cuentas demo: úsalas como quieras, lo que cambies se borra al salir.
              <br />
              {`Contraseña ${DEMO_PASSWORD} · código de dos pasos ${DEMO_CODE}`}
            </p>
            <ul className="datil-demo-accounts">
              {DEMO_ACCOUNTS.map((a) => (
                <li key={a.username}>
                  <button
                    type="button"
                    className="datil-link"
                    onClick={() => {
                      setUsername(a.username);
                      setPassword(DEMO_PASSWORD);
                    }}
                  >
                    {a.role}: <b>{a.username}</b>
                  </button>
                  <div>{a.about}</div>
                </li>
              ))}
            </ul>
          </div>
        )}
      </form>
    </div>
  );
}
