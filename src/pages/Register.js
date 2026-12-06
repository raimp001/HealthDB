import React, { useEffect, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { motion } from 'framer-motion';
import { API_URL, apiFetch, dashboardForRole, saveSession } from '../lib/api';

const AUDIENCE = {
  patient: {
    label: 'Patient and caregiver advisors',
    body: 'HealthDB is not accepting medical records. We are inviting patients and caregivers to help evaluate consent language, privacy controls, and access-log concepts using synthetic examples.',
    interest: 'patient',
  },
  institution: {
    label: 'Institutional design partners',
    body: 'We are looking for research, privacy, informatics, and governance teams to review the prototype and define the controls required before any institutional integration.',
    interest: 'institution',
  },
  researcher: {
    label: 'Research pilot partners',
    body: 'Researchers can request a guided evaluation of cohort and study workflows using synthetic data. Production datasets and self-service exports are not available.',
    interest: 'researcher',
  },
};

// The same four checks the API enforces (api/main.py validate_password_strength),
// shown as you type so nobody has to fail the server's check to learn it.
const PASSWORD_CHECKS = [
  { label: 'At least 12 characters', test: (value) => value.length >= 12 },
  { label: 'An uppercase and a lowercase letter', test: (value) => /[A-Z]/.test(value) && /[a-z]/.test(value) },
  { label: 'A digit', test: (value) => /[0-9]/.test(value) },
  { label: 'A symbol, such as ! @ # $ % & * ?', test: (value) => /[!@#$%^&*(),.?":{}|<>]/.test(value) },
];

const ROLE_COPY = {
  patient: {
    title: 'I am a patient or caregiver',
    detail: 'See how consent, access logs and withdrawal work, using synthetic examples. Do not enter your real medical records — this pilot cannot accept them yet.',
  },
  researcher: {
    title: 'I am a researcher',
    detail: 'Explore cohort and study workflows on synthetic data. Researcher access to study tools is approved by a person, not granted on sign-up.',
  },
};

const inputClass = 'w-full px-4 py-3 bg-white/5 border border-white/10 text-white placeholder-white/30 focus:border-white/30 focus:outline-none transition-colors';

function InviteOnly({ audience, checkFailed }) {
  return (
    <>
      <div className="mb-10">
        <p className="text-xs uppercase tracking-[0.2em] text-amber-300 mb-4">Invite-only pilot</p>
        <h1 className="heading-display text-4xl md:text-5xl mb-5">Request access, don’t upload data</h1>
        <p className="text-white/60 text-lg leading-relaxed">{audience.body}</p>
        {checkFailed && (
          <p className="text-sm text-white/40 mt-4">
            We couldn’t check whether sign-up is open right now, so we’re showing the request route.
          </p>
        )}
      </div>

      <div className="border border-white/10 bg-black/50 p-6 md:p-8 mb-6">
        <p className="text-sm font-medium mb-5">{audience.label}</p>
        <div className="grid sm:grid-cols-3 gap-4 mb-8">
          {[
            ['Environment', 'Synthetic data only'],
            ['Access', 'Guided and invite-only'],
            ['Use', 'Workflow evaluation'],
          ].map(([label, value]) => (
            <div key={label} className="border-l border-white/15 pl-4">
              <p className="text-xs uppercase tracking-wider text-white/30 mb-1">{label}</p>
              <p className="text-sm text-white/70">{value}</p>
            </div>
          ))}
        </div>

        <div className="flex flex-col sm:flex-row gap-3">
          <Link
            to={`/contact?interest=${audience.interest}`}
            className="px-6 py-3 bg-white text-black text-center text-sm font-medium hover:bg-gray-100 transition-colors"
          >
            Request pilot access
          </Link>
          <Link
            to="/login"
            className="px-6 py-3 border border-white/20 text-center text-sm hover:bg-white/5 transition-colors"
          >
            Sign in with an invitation
          </Link>
        </div>
      </div>
    </>
  );
}

function SignUpForm({ initialRole }) {
  const navigate = useNavigate();
  const [role, setRole] = useState(initialRole);
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [organization, setOrganization] = useState('');
  const [password, setPassword] = useState('');
  const [acknowledged, setAcknowledged] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  const unmet = PASSWORD_CHECKS.filter((check) => !check.test(password));

  const handleSubmit = async (event) => {
    event.preventDefault();
    setError('');
    if (unmet.length) {
      setError(`Your password still needs: ${unmet.map((check) => check.label.toLowerCase()).join(', ')}.`);
      return;
    }
    if (!acknowledged) {
      setError('Please confirm you won’t enter real medical records or identifiers.');
      return;
    }
    setSubmitting(true);
    try {
      const response = await apiFetch(`${API_URL}/api/auth/register`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: name.trim(),
          email: email.trim(),
          password,
          user_type: role,
          organization: role === 'researcher' && organization.trim() ? organization.trim() : null,
        }),
      });
      const data = await response.json();
      saveSession(data);
      navigate(dashboardForRole(data.user.user_type), { replace: true });
    } catch (err) {
      setError(err.message || 'We couldn’t create your account. Please try again.');
      setSubmitting(false);
    }
  };

  return (
    <>
      <div className="mb-8">
        <p className="text-xs uppercase tracking-[0.2em] text-emerald-300 mb-4">Pilot enrollment is open</p>
        <h1 className="heading-display text-4xl md:text-5xl mb-5">Create your account</h1>
        <p className="text-white/60 text-lg leading-relaxed">
          Everything you will see inside uses synthetic data. Nothing here is real patient information, and nothing you do here is medical care.
        </p>
      </div>

      <form onSubmit={handleSubmit} className="border border-white/10 bg-black/50 p-6 md:p-8 mb-6 space-y-6" noValidate>
        {error && (
          <div role="alert" className="p-4 bg-red-500/10 border border-red-500/20 text-red-300 text-sm">
            {error}
          </div>
        )}

        <fieldset>
          <legend className="block text-sm text-white/70 mb-3">Who are you joining as?</legend>
          <div className="grid sm:grid-cols-2 gap-3">
            {Object.entries(ROLE_COPY).map(([value, copy]) => (
              <label
                key={value}
                className={`block cursor-pointer border p-4 transition-colors ${role === value ? 'border-emerald-300/70 bg-emerald-300/5' : 'border-white/10 hover:border-white/25'}`}
              >
                <input
                  type="radio"
                  name="role"
                  value={value}
                  checked={role === value}
                  onChange={() => setRole(value)}
                  className="sr-only"
                />
                <span className="block text-sm font-medium mb-1">{copy.title}</span>
                <span className="block text-xs text-white/50 leading-relaxed">{copy.detail}</span>
              </label>
            ))}
          </div>
        </fieldset>

        <div>
          <label htmlFor="register-name" className="block text-sm text-white/70 mb-2">Your name</label>
          <input id="register-name" name="name" autoComplete="name" required value={name}
            onChange={(e) => setName(e.target.value)} className={inputClass} />
        </div>

        <div>
          <label htmlFor="register-email" className="block text-sm text-white/70 mb-2">Email</label>
          <input id="register-email" name="email" type="email" autoComplete="email" required value={email}
            onChange={(e) => setEmail(e.target.value)} className={inputClass} placeholder="you@example.com" />
        </div>

        {role === 'researcher' && (
          <div>
            <label htmlFor="register-organization" className="block text-sm text-white/70 mb-2">
              Institution <span className="text-white/35">(optional)</span>
            </label>
            <input id="register-organization" name="organization" autoComplete="organization" value={organization}
              onChange={(e) => setOrganization(e.target.value)} className={inputClass} />
          </div>
        )}

        <div>
          <label htmlFor="register-password" className="block text-sm text-white/70 mb-2">Password</label>
          <input id="register-password" name="password" type="password" autoComplete="new-password" required
            value={password} onChange={(e) => setPassword(e.target.value)} className={inputClass}
            aria-describedby="register-password-rules" />
          <ul id="register-password-rules" className="mt-3 space-y-1 text-xs">
            {PASSWORD_CHECKS.map((check) => {
              const met = check.test(password);
              return (
                <li key={check.label} className={met ? 'text-emerald-300' : 'text-white/40'}>
                  <span aria-hidden="true">{met ? '✓ ' : '○ '}</span>
                  {check.label}
                  <span className="sr-only">{met ? ' (met)' : ' (not yet)'}</span>
                </li>
              );
            })}
          </ul>
        </div>

        <label className="flex gap-3 items-start text-sm text-white/70 cursor-pointer">
          <input type="checkbox" name="acknowledged" checked={acknowledged}
            onChange={(e) => setAcknowledged(e.target.checked)} className="mt-1" />
          <span>
            I understand this pilot uses synthetic data only. I won’t enter real medical records,
            patient names, dates of birth, or other identifiers.
          </span>
        </label>

        <button
          type="submit"
          disabled={submitting}
          className="w-full py-4 bg-white text-black text-xs uppercase tracking-wider font-medium hover:bg-gray-100 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {submitting ? 'Creating your account…' : 'Create account'}
        </button>

        <p className="text-center text-white/40 text-sm">
          Already have an account?{' '}
          <Link to="/login" className="text-white hover:text-emerald-300 transition-colors">Sign in</Link>
        </p>
      </form>
    </>
  );
}

const Register = () => {
  const [searchParams] = useSearchParams();
  const requestedType = searchParams.get('type');
  const audience = AUDIENCE[requestedType] || AUDIENCE.researcher;
  // 'checking' | 'open' | 'closed' | 'unknown'
  const [enrollment, setEnrollment] = useState('checking');

  useEffect(() => {
    let current = true;
    apiFetch(`${API_URL}/api/auth/registration`)
      .then((response) => response.json())
      .then((data) => { if (current) setEnrollment(data.open === true ? 'open' : 'closed'); })
      .catch(() => { if (current) setEnrollment('unknown'); });
    return () => { current = false; };
  }, []);

  // Institutions cannot self-register: their access is an agreement, not an account.
  const showForm = enrollment === 'open' && requestedType !== 'institution';

  return (
    <div className="relative min-h-screen bg-black flex items-center justify-center py-24 px-4 sm:px-6 text-white">
      <div className="absolute inset-0 gradient-bg opacity-50" />
      <div className="absolute inset-0 grid-pattern" />

      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.5 }}
        className="relative z-10 w-full max-w-2xl"
      >
        {enrollment === 'checking' ? (
          <p role="status" className="text-white/60">Checking whether sign-up is open…</p>
        ) : showForm ? (
          <SignUpForm initialRole={requestedType === 'patient' ? 'patient' : 'researcher'} />
        ) : (
          <InviteOnly audience={audience} checkFailed={enrollment === 'unknown'} />
        )}

        <p className="text-xs text-white/35 leading-relaxed">
          Do not submit patient identifiers, protected health information, or clinical records.
          HealthDB has no production data partnerships or third-party compliance certifications.
        </p>
      </motion.div>
    </div>
  );
};

export default Register;
