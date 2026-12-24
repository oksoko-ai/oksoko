# Oksoko’ya katkıda bulunma

> Bu sayfa [İngilizce aslının](../../CONTRIBUTING.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

**Oksoko**’ya katkıda bulunmak istediğiniz için teşekkürler!

## Geliştirme ortamının kurulumu

Oksoko Çekirdeği, Python 3.11 ve üzerinin standart kütüphanesini kullanır. Çalışma zamanında ek bağımlılığı yoktur.

```bash
git clone https://github.com/oksoko-ai/oksoko.git
cd oksoko
PYTHONPATH=src python3 -B -W default -m unittest discover -s tests -v
```

## Katkı kuralları

1. **Çekirdeğin bağımsızlığını koruyun.** `src/oksoko/` içindeki çekirdek modülleri belirli bir yapay zekâ sağlayıcısının SDK’sına veya harici bir yönetim sistemine bağımlı olmamalıdır.
2. **Bağdaştırıcı değişiklikleri.** Her yeni bağdaştırıcı `src/oksoko/adapters/base.py` içindeki `BaseAdapter` sınıfını uygulamalı ve yeteneklerini açıkça bildirmelidir. Desteklenmeyenleri `unsupported` olarak işaretleyin. Canlı kimlik bilgileri gerektirmeyen, aynı koşullarda aynı sonucu veren birim testleri ekleyin.
3. **Güvenlik.** API anahtarlarını, oturum belirteçlerini, `.env` dosyalarını veya özel günlükleri asla commit’e eklemeyin. Tüm alt süreçleri argüman dizileriyle çağırın (`shell=False`).
4. **Belgeler ve testler.** Her yeni davranış için belgeleri güncelleyin ve aynı koşullarda aynı sonucu veren testler ekleyin. Benzetim testlerini gerçek CLI doğrulama raporlarından ayrı tutun.
5. **Lisans.** Tüm katkılar Elastic License 2.0 (ELv2) (`Elastic-2.0`) ile lisanslanır.

Kurulumu A çalışma dizininden yapın. B çalışma dizininde geliştirme yaparken A’yı ayrı tutun. Yazma yetkili yöneticileri yalnızca B’de çalıştırın ve teslimatları orada uygulayın. A’yı güncellemek için incelenmiş bir commit’ten yeniden kurun.
