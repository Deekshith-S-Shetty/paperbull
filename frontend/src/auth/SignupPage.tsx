import { Link, Navigate, useNavigate } from "react-router";
import { useAuth } from "./AuthContext";
import { AuthForm } from "./LoginPage";

export function SignupPage() {
  const { state, signup } = useAuth();
  const navigate = useNavigate();
  if (state.status === "authenticated") return <Navigate to="/" replace />;
  return (
    <AuthForm
      title="Create your PaperBull account"
      submitLabel="Create account"
      passwordHint="At least 10 characters"
      autoCompletePassword="new-password"
      onSubmit={async (email, password) => {
        await signup(email, password);
        navigate("/", { replace: true });
      }}
      footer={
        <>
          Already have an account? <Link to="/login" className="text-emerald-700 underline">Log in</Link>
        </>
      }
    />
  );
}
