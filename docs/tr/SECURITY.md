# Güvenlik politikası

> Bu sayfa [İngilizce aslının](../../SECURITY.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

## Temel güvenlik güvenceleri
- **Kimlik bilgileri toplanmaz.** Oksoko tarayıcı çerezlerini okumaz, başka uygulamalardan OAuth belirteçlerini kopyalamaz ve belgelenmemiş dahili ücretlendirme uç noktalarını çağırmaz.
- **Ücretli hizmete sessiz geçiş yapılmaz.** Yönetilen çalıştırma için `allow_paid_api_fallback: false` gerekir.
- **Varsayılan çalışma alanı yereldir.** Oksoko varsayılan olarak ağ bağlantı noktası açmaz. MCP yalnızca yerel `stdio` üzerinden çalışır. Varsayılan kip `--read-only`’dir.
- **Süreç ve çalışma alanı yalıtımı.** Tüm CLI çağrılarında argüman dizileri (`shell=False`), yalıtılmış `stdin` ve doğrulanmış yollar kullanılır. Böylece dizin dışına çıkış, sembolik bağlantılarla kaçış ve etkin harici Git çalışma dizini filtreleri engellenir. Günlük kaydı sınırlıdır, özel durum dizinlerinin izinleri `0700`’dür ve gizli bilgiler maskelenir. Salt okunur kip ajanın neyi değiştirebileceğini sınırlar, yerel bir CLI ajanının neyi okuyabileceğini sınırlamaz (hesabınızın okuyabildiği diğer dosyaları yine okuyabilir); okuma teknik olarak projeyle sınırlanmadıkça başlatmayı reddetmek için `--read-limit project` (MCP’de `read_limit: "project"`) kullanın.
- **Rol ve kullanım hakkı denetimi.** Çalışan ajanlar kendilerine iş devredemez ve `DIRECTOR` yetkisi varmış gibi davranamaz. Nesil numarası sürekli artan belirteçler, yetkisi eskimiş yöneticileri engeller.

## Güvenlik açığı bildirme
Güvenlik sorunlarını herkese açık bir bildirim açmadan, `oksoko-ai/oksoko` deposundaki GitHub Security Advisories üzerinden özel olarak bildirin. Sorunu tekrarlama adımlarını ve etkisine ilişkin değerlendirmenizi ekleyin.

Ayrıntılı tehdit modeli ve veri saklama politikası için [docs/SECURITY.md](docs/SECURITY.md) belgesine bakın.
