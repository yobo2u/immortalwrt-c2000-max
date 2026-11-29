include $(TOPDIR)/rules.mk

PKG_NAME:=c2000max-site
PKG_VERSION:=1
PKG_RELEASE:=1
PKG_LICENSE:=GPL-2.0-or-later

include $(INCLUDE_DIR)/package.mk

define Package/c2000max-site
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=Site configuration applied on first boot
  DEPENDS:=+dnsmasq-full +firewall4
  PKGARCH:=all
endef

define Package/c2000max-site/description
 Applies the owner's site configuration (DNS forwarding, policy routes,
 firewall rules, passwall2 shunt rules) on the first boot of a freshly
 written image. The settings themselves come from ./payload/site.sh, which
 the build decrypts from site/c2000max-site.enc; without it the package
 only keeps NetBird's DNS forwarding address current.
endef

define Build/Compile
endef

define Package/c2000max-site/install
	$(INSTALL_DIR) $(1)/etc/uci-defaults $(1)/etc/hotplug.d/net $(1)/usr/share/c2000max-site
	$(INSTALL_BIN) ./files/99-zz-c2000max-site $(1)/etc/uci-defaults/99-zz-c2000max-site
	$(INSTALL_BIN) ./files/90-c2000max-netbird-dns $(1)/etc/hotplug.d/net/90-c2000max-netbird-dns
	$(if $(wildcard ./payload/site.sh),$(INSTALL_DATA) ./payload/site.sh $(1)/usr/share/c2000max-site/site.sh)
endef

$(eval $(call BuildPackage,c2000max-site))
