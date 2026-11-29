include $(TOPDIR)/rules.mk

PKG_NAME:=c2000max-ssh-guard
PKG_VERSION:=1
PKG_RELEASE:=1
PKG_LICENSE:=GPL-2.0-or-later

include $(INCLUDE_DIR)/package.mk

define Package/c2000max-ssh-guard
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=Keep SSH away from the WAN side and prefer key login
  DEPENDS:=+dropbear +firewall4
  PKGARCH:=all
endef

define Package/c2000max-ssh-guard/description
 Adds a firewall rule that rejects SSH from the wan zone, and turns off
 password login once an authorized key is installed.
endef

define Build/Compile
endef

define Package/c2000max-ssh-guard/install
	$(INSTALL_DIR) $(1)/etc/uci-defaults
	$(INSTALL_BIN) ./files/99-c2000max-ssh-guard $(1)/etc/uci-defaults/99-c2000max-ssh-guard
endef

$(eval $(call BuildPackage,c2000max-ssh-guard))
