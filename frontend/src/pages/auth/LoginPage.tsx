import React, { useState, useEffect } from 'react'
import { Form, Input, Button, Card, Typography, Alert, Tabs } from 'antd'
import type { TabsProps } from 'antd'
import { UserOutlined, LockOutlined, SafetyCertificateOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { login, ldapLogin, getMe, getSsoLoginUrl, getLoginOptions } from '@/api/auth'
import { useAuthStore } from '@/store/auth'

type Method = 'ldap' | 'sso' | 'local'

const errorText = (e: any, fallback: string): string => {
  const detail = e?.response?.data?.detail
  return typeof detail === 'string' && detail ? detail : fallback
}

export default function LoginPage() {
  const navigate = useNavigate()
  const setAuth  = useAuthStore((s) => s.setAuth)

  const [error,       setError]       = useState('')
  const [method,      setMethod]      = useState<Method>('ldap')   // LDAP is the default tab
  const [ldapEnabled, setLdapEnabled] = useState(true)
  const [ldapDomain,  setLdapDomain]  = useState('mobifone.vn')
  const [ssoEnabled,  setSsoEnabled]  = useState(true)
  const [ldapLoading, setLdapLoading] = useState(false)
  const [loading,     setLoading]     = useState(false)
  const [ssoLoading,  setSsoLoading]  = useState(false)

  useEffect(() => {
    // Ask the server which login methods are enabled
    getLoginOptions()
      .then((o) => {
        setLdapEnabled(o.ldap_enabled)
        setSsoEnabled(o.sso_enabled)
        if (o.ldap_default_domain) setLdapDomain(o.ldap_default_domain)
        setMethod(o.default_method)
      })
      .catch(() => {
        // backend without /login-options: behave like the previous version (SSO + local)
        setLdapEnabled(false)
        setMethod('sso')
      })
  }, [])

  const finishLogin = async (accessToken: string) => {
    localStorage.setItem('sl_token', accessToken)
    const me = await getMe()
    setAuth(me, accessToken)
    navigate('/')
  }

  // ── LDAP / Active Directory ──────────────────────────────────────────────
  const onLdapFinish = async (values: { username: string; password: string }) => {
    setLdapLoading(true)
    setError('')
    try {
      const { access_token } = await ldapLogin(values.username.trim(), values.password)
      await finishLogin(access_token)
    } catch (e: any) {
      localStorage.removeItem('sl_token')
      setError(errorText(e, 'Không thể đăng nhập bằng LDAP'))
    } finally {
      setLdapLoading(false)
    }
  }

  // ── Local account ────────────────────────────────────────────────────────
  const onLocalFinish = async (values: { username: string; password: string }) => {
    setLoading(true)
    setError('')
    try {
      const { access_token } = await login(values.username, values.password)
      await finishLogin(access_token)
    } catch {
      setError('Tên đăng nhập hoặc mật khẩu không đúng')
    } finally {
      setLoading(false)
    }
  }

  // ── SSO MobiFone (Keycloak) ──────────────────────────────────────────────
  const handleSsoLogin = async () => {
    setSsoLoading(true)
    setError('')
    try {
      const { url, state } = await getSsoLoginUrl()
      // Store state for validation in the callback page
      sessionStorage.setItem('sso_state', state)
      // Redirect browser to Keycloak login
      window.location.href = url
    } catch (e: any) {
      setError(errorText(e, 'Không thể kết nối SSO'))
      setSsoLoading(false)
    }
  }

  const ldapForm = (
    <Form name="ldap" layout="vertical" onFinish={onLdapFinish} autoComplete="on">
      <Form.Item
        name="username"
        rules={[{ required: true, message: 'Vui lòng nhập tài khoản' }]}
      >
        <Input
          prefix={<UserOutlined />}
          placeholder="Tài khoản (vd: nguyenvana)"
          size="large"
          autoComplete="username"
          autoFocus
        />
      </Form.Item>
      <Form.Item
        name="password"
        rules={[{ required: true, message: 'Nhập mật khẩu' }]}
      >
        <Input.Password
          prefix={<LockOutlined />}
          placeholder="Mật khẩu"
          size="large"
          autoComplete="current-password"
        />
      </Form.Item>
      <Form.Item style={{ marginBottom: 8 }}>
        <Button type="primary" htmlType="submit" block size="large" loading={ldapLoading}>
          Đăng nhập
        </Button>
      </Form.Item>
      <Typography.Text
        type="secondary"
        style={{ display: 'block', textAlign: 'center', fontSize: 11 }}
      >
        Sử dụng tài khoản &amp; mật khẩu miền @{ldapDomain}
      </Typography.Text>
    </Form>
  )

  const ssoPanel = (
    <div>
      <Button
        type="primary"
        block
        size="large"
        icon={<SafetyCertificateOutlined />}
        loading={ssoLoading}
        onClick={handleSsoLogin}
        style={{
          background: 'linear-gradient(135deg, #e65c00, #f9d423)',
          border: 'none',
          marginBottom: 8,
          fontWeight: 600,
          color: '#fff',
        }}
      >
        Đăng nhập bằng SSO MobiFone
      </Button>
      <Typography.Text
        type="secondary"
        style={{ display: 'block', textAlign: 'center', fontSize: 11 }}
      >
        Sử dụng tài khoản MobiFone (@mobifone.vn)
      </Typography.Text>
    </div>
  )

  const localForm = (
    <Form name="local" layout="vertical" onFinish={onLocalFinish} autoComplete="off">
      <Form.Item
        name="username"
        rules={[{ required: true, message: 'Vui lòng nhập tên đăng nhập' }]}
      >
        <Input prefix={<UserOutlined />} placeholder="Tên đăng nhập" size="large" />
      </Form.Item>
      <Form.Item
        name="password"
        rules={[{ required: true, message: 'Nhập mật khẩu' }]}
      >
        <Input.Password prefix={<LockOutlined />} placeholder="Mật khẩu" size="large" />
      </Form.Item>
      <Form.Item style={{ marginBottom: 0 }}>
        <Button type="default" htmlType="submit" block size="large" loading={loading}>
          Đăng nhập Local
        </Button>
      </Form.Item>
    </Form>
  )

  const items: TabsProps['items'] = [
    ...(ldapEnabled ? [{ key: 'ldap',  label: 'LDAP',         children: ldapForm }] : []),
    ...(ssoEnabled  ? [{ key: 'sso',   label: 'SSO MobiFone', children: ssoPanel  }] : []),
    { key: 'local', label: 'Tài khoản local', children: localForm },
  ]

  return (
    <div style={{
      minHeight: '100vh',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      background: 'linear-gradient(135deg,#1a1a2e,#16213e,#0f3460)',
    }}>
      <Card style={{
        width: 420,
        borderRadius: 12,
        boxShadow: '0 20px 60px rgba(0,0,0,.3)',
      }}>
        <div style={{ textAlign: 'center', marginBottom: 24 }}>
          <div style={{ fontSize: 48 }}>📡</div>
          <Typography.Title level={2} style={{ margin: 0 }}>SiteLink</Typography.Title>
          <Typography.Text type="secondary">
            Hệ thống quản lý dữ liệu tối ưu
          </Typography.Text>
        </div>

        {error && (
          <Alert
            message={error}
            type="error"
            showIcon
            style={{ marginBottom: 16 }}
            closable
            onClose={() => setError('')}
          />
        )}

        <Tabs
          centered
          activeKey={method}
          onChange={(k) => { setMethod(k as Method); setError('') }}
          items={items}
        />

        <Typography.Text
          type="secondary"
          style={{ display: 'block', textAlign: 'center', fontSize: 11, marginTop: 8 }}
        >
          Truy cập từ: {window.location.host}
        </Typography.Text>
      </Card>
    </div>
  )
}
