# Oksoko proje talimatları (`AGENTS.md`)

> Bu sayfa [İngilizce aslının](../../AGENTS.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

Bu depo, kendi sunucunuzda barındırabileceğiniz, sağlayıcıdan bağımsız ve kotayı gözeten çok ajanlı düzenleme platformu **Oksoko**'nun kaynak kodunu içerir.

## Çalışma kuralları

- **Dil:** Kaynak kodu, CLI çıktıları, testler, commit iletileri ve teknik belgeler **İngilizce** yazılır.
- **Çekirdeğin bağımsızlığı:** `src/oksoko/` içine hiçbir yapay zekâ sağlayıcısının SDK'sına, ücretli API anahtarına veya üçüncü taraf düzenleme aracına (örneğin Hermes Agent) zorunlu bağımlılık eklemeyin.
- **Sıfır çalışma zamanı bağımlılığı (Çekirdek):** `src/oksoko/` yalnızca Python 3.11+ standart kütüphanesiyle çalışabilmelidir.
- **Önce güvenlik:**
  - Ajan CLI'lerini veya kullanıcıdan gelen istemleri çalıştırırken asla `shell=True` kullanmayın.
  - Kullanıcının kaydedilmemiş değişiklikler içeren Git çalışma ağacını sessizce değiştirmeyin, değişiklikleri stash'e almayın veya ağacı sıfırlamayın.
  - Çerezleri kazımayın, başka araçlardan OAuth belirteçleri çıkarmayın ve sağlayıcı kullanım sınırlarını aşmaya çalışmayın.
  - Kimlik bilgilerini, API anahtarlarını, `.env` değerlerini veya kişisel belirteçleri çıktıya ya da commit'e eklemeyin.
- **Bellek düzeni:** Kapsamlı bir işe başlamadan önce `devam.md` dosyasını okuyun. Her önemli aşama tamamlandığında kullanıcının elle yazdığı notları silmeden dosyayı güncelleyin.
  - İstisna: Oksoko'nun yönettiği bir çalışan ajan olarak yalıtılmış bir çalışma kopyasında (worktree) çalışıyorsanız `devam.md` oluşturmayın veya değiştirmeyin. Git bu dosyayı yok saydığı için çalışan ajanın değişikliği teslimatı incelemede bekletir. Notlarınızı son özete yazın. `devam.md` dosyasını yönetici veya proje sahibi günceller.
- **Test:** Her değişiklikten sonra `PYTHONPATH=src python3 -B -W default -m unittest discover -s tests -v` çalıştırın. Sahte bağdaştırıcı testleri her seferinde aynı sonucu vermeli ve gerçek CLI duman testlerinden ayrı tutulmalıdır.

Çalışan Oksoko kurulumu için ayrı bir çalışma dizini kullanın. Teslimatları uygulama, yazma yetkili yöneticileri çalıştırma ve değişiklikleri doğrulama işlemlerini bir geliştirme çalışma dizininde yapın. Kurulu kaynağı incelemeden geçmiş bir commit'ten güncelleyin.
