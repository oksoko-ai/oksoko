# Araç bağlayıcısı SDK 1.0 uyumluluk kontrolleri

> Bu sayfa [İngilizce aslının](../../CONNECTOR_SDK.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

Standart kütüphanedeki `unittest` test takımında `oksoko.connector_kit.ConnectorContractChecks` kullanın. Yeni bir `ToolConnector` test örneği, beklenen bağlayıcı kimliği ve bildirilen eylemler ile operatör onayı gerektiren bildirilmiş bir eylem sağlayın.

```python
# tests/test_connector_contract.py
import unittest

from oksoko.connector_kit import ConnectorContractChecks

from my_connector import make_offline_connector


class MyConnectorContractTests(ConnectorContractChecks, unittest.TestCase):
    expected_connector_id = "my-connector"
    expected_actions = frozenset({"read", "update"})
    approval_action = "update"

    def make_connector(self):
        return make_offline_connector()
```

Oksoko ve bağlayıcınız Python'da içe aktarılabilir durumdayken kontrolleri projenizin kök dizininden çalıştırın.

```sh
python -m unittest discover -s tests -p 'test_connector_contract.py' -v
```

Kit her test için bellekte yeni bir `ConnectorRegistry` kullanır. Bildirilen yeteneklerin keşfini, varsayılan reddi ve izinlerin tam olarak belirtilen çalışma alanına ve projeye verilmesini denetler. Ayrıca eşleşen özetle onayı, yanlış özetin veya tekrarın reddini ve gönderim sırasında istisna oluştuğunda onayın tüketilmesini kontrol eder.

Test örneğinin oluşturulması, üst veriler ve `requires_approval()` çevrimdışı çalışmalı ve kimlik doğrulama gerektirmemelidir. Kit `dry_run()` ve `execute()` yerine bellek içi taklitler kullanır. Bağlayıcıya özgü davranışı doğrulamanız gerekiyorsa bu işleyicileri çevrimdışı bir arka uçla ayrı ayrı sınayın.

## Programdan çağrılan doğrulayıcı ve başvuru tanımlayıcıları

SDK, `unittest` dışında programdan çevrimdışı kontrol yapmak için `CONNECTOR_SDK_VERSION` (`"1.0"`) ve `verify_connector_contract(connector, *, expected_actions=None, approval_action=None)` sunar:

- **SDK sürümü:** `connector.contract_version == CONNECTOR_SDK_VERSION` koşulunu doğrular.
- **Yetenek keşfi:** Bildirilen eylemlerin önceden izin verilmeden listelendiğini doğrular.
- **Çalışma alanı izin sınırları:** Varsayılan reddi, bildirilmemiş eylemlerin veya boş kapsamların reddini ve çalışma alanı/proje çiftleri arasındaki yalıtımı doğrular.
- **Tek kullanımlık onay:** Onay gerekliliğini, onayın özete ve parametrelere bağlanmasını ve tekrar kullanımın reddini doğrular.
- **Sırların maskelenmesi ve hata yönetimi:** Yoklamadaki sırların maskelendiğini ve başarısız gönderimlerin yeniden denenmeden onaylarını tükettiğini doğrular.

`reference_connectors()` beş çevrimdışı başvuru tanımlayıcısı döndürür (`github`, `gitlab`, `web_research`, `calendar` ve `social`). Okuma eylemleri onay gerektirmez. Yan etkisi olan eylemler operatörün açık onayını gerektirir ve ağ çağrısı yapmaz.

## Kapsamı sınırlı HTTPS bağlayıcıları

`real_connectors()`, GitHub ve Web Research ile birlikte GitLab'ı da içerir. `custom_api` eklemek için `custom_api_hosts=["api.example.com"]` geçirin. Gönderimden önce her eylemi kaydedin ve tam olarak belirlenmiş bir çalışma alanı ve proje için yetkilendirin.

| Bağlayıcı | Eylem | Parametreler |
| --- | --- | --- |
| gitlab | read_issue, read_merge_request | project (dize olarak sayısal kimlik veya namespace/project), iid (pozitif tamsayı) |
| custom_api | get | url |
| custom_api | post, put, patch, delete | url ve isteğe bağlı JSON gövdesi |

GitLab, gitlab.com üzerinden iş kaydının veya birleştirme isteğinin seçili üst verilerini döndürür. Özel projeler için `oksoko.connector_scoped_api` içindeki `GitLabConnector(token=...)` nesnesini operatörün sağladığı kimlik bilgisiyle oluşturun. Özel bağlayıcı, HTTP üzerinden sunulan MCP API istekleri dahil JSON uç noktalarını kabul eder. POST ile taşınan okuma işlemleri dahil GET dışındaki her istek için kayıt sisteminin hazırlama/onaylama akışını kullanın. Onaydan önce yöntemi, hedefi ve gövdeyi inceleyin. GET iznini yalnızca GET isteği salt okuma yapan uç noktalara verin. 443 numaralı bağlantı noktasında HTTPS sunan ana bilgisayar adlarını küçük harfle ve tam olarak belirtin. Tüm DNS yanıtları genel adres olmalıdır. Soket, TLS ana bilgisayar adı doğrulamasıyla doğrudan doğrulanmış bir adrese bağlanır. Yönlendirmeler reddedilir. Varsayılan istek süresi 10 saniye, yanıt sınırı 1 MiB'dir. Yanıtlar JSON biçimindedir. Hassas alanlar ve tanınabilir kimlik bilgileri maskelenir.

Yeni bir çevrimdışı test örneğinde `oksoko.sdk_compliance.verify_connector_compliance(connector)` çağırın. `.ok` bayrağı ve JSON uyumlu `.to_dict()` çıktısı SDK sürümünü, eylemleri, verilen izinleri, onay bildirim türlerini, teyidi, maskelemeyi ve kayıt sistemi üzerinden hata yönetimini kapsar. Kayıt sistemi testleri eylem işleyicilerini taklit eder. Her işleyicinin davranışını, çıktılarını ve aktarımını ayrıca sınayın.
