# --- Headlamp Dashboard ---
resource "authentik_property_mapping_provider_scope" "headlamp_openid" {
  name       = "Headlamp OpenID Claims"
  scope_name = "openid"
  expression = <<-EOT
    return {
      "email": request.user.email,
      "preferred_username": request.user.username,
      "name": request.user.name,
      "groups": [group.name for group in request.user.groups.all()],
    }
  EOT
}

resource "authentik_provider_oauth2" "headlamp" {
  name                = "Headlamp"
  client_type         = "confidential"
  authentication_flow = data.authentik_flow.default-authentication-flow.id
  authorization_flow  = data.authentik_flow.default-authorization-flow.id
  invalidation_flow   = data.authentik_flow.default-invalidation-flow.id
  client_id           = "headlamp"
  client_secret       = var.headlamp_client_secret
  grant_types = [
    "authorization_code",
    "refresh_token"
  ]
  property_mappings = [
    authentik_property_mapping_provider_scope.headlamp_openid.id,
    data.authentik_property_mapping_provider_scope.scope_profile.id,
    data.authentik_property_mapping_provider_scope.scope_email.id
  ]
  signing_key = data.authentik_certificate_key_pair.default.id
  allowed_redirect_uris = [
    {
      matching_mode = "strict",
      url           = var.headlamp_redirect_uri
    }
  ]
}

resource "authentik_application" "headlamp" {
  name              = "Headlamp"
  slug              = "headlamp"
  protocol_provider = authentik_provider_oauth2.headlamp.id
  group             = "Infrastructure"
}

resource "authentik_policy_binding" "headlamp_admins" {
  target = authentik_application.headlamp.uuid
  group  = authentik_group.admins.id
  order  = 0
}