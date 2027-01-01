"""Shared browser panel catalogs and presentation helpers."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping
from typing import Any

DEFAULT_LANGUAGE = "tr"
DEFAULT_UI_MODE = "simple"
LANGUAGES = ("tr", "en")
UI_MODES = ("simple", "expert")

# Dotted keys group related UI strings. Each entry has Turkish and English text.
_TRANSLATIONS = {
    'council.help': ('Kayıtlı bir proje için konsül çalıştırın veya sonuçlarını okuyun.', 'Run a registered project council or read its results.'),
    'council.run': ('Projeyi inceleyip bulguları birleştirin.', 'Review the project and synthesize findings.'),
    'council.status': ('Konsül özetini gösterin.', 'Show the council summary.'),
    'council.show': ('Özeti ve kaydedilen raporları okuyun.', 'Read the summary and saved reports.'),
    'council.members_help': ('İncelemecilerin adlarını virgülle ayırın.', 'Comma-separated reviewer names.'),
    'council.chair_help': ('Bulguları birleştirecek ajanı seçin.', 'Name the agent that synthesizes findings.'),
    'council.auditor_help': ('Teslimatı denetleyecek ajanı seçin.', 'Name the independent deliverable auditor.'),
    'council.fix_help': ('Yalıtılmış bir düzeltme hazırlatıp denetletin.', 'Produce and audit an isolated fix.'),
    'council.timeout_help': ('Her ajan görevinin süresini saniye olarak belirtin.', 'Timeout in seconds for each agent task.'),
    'council.project_help': ('Kayıtlı proje dizinini seçin.', 'Select the registered project directory.'),
    'council.started': ('Konsül {id}', 'Council {id}'),
    'council.skipped': ('Atlandı', 'Skipped'),
    'council.findings': ('Bulgular', 'Findings'),
    'council.audit': ('Denetim', 'Audit'),
    'council.review': ('İnceleme', 'Review'),
    'council.brief': ('Bir inceleme talebi girin.', 'Enter a council brief.'),
    'council.members': ('Her incelemeci için bir ajan adı girin.', 'Enter an agent name for each reviewer.'),
    'council.not_found': ('Bu projede böyle bir konsül bulunamadı.', 'Council not found in this project.'),
    'council.unsafe_state': ('Konsül için proje dışında özel bir durum dizini kullanın.', 'Council records require private state outside the project checkout.'),
    'council.git': ('Düzeltme için en az bir commit içeren temiz bir Git çalışma dizini kullanın.', 'Council fixes require a clean Git checkout with a base commit.'),
    'council.internal': ('Konsül için sohbet alanı dışında kayıtlı bir proje seçin.', 'Select a registered project outside the internal conversation workspace for a council.'),
    'council.quorum': ('Konsül için farklı ajan ailelerinden ve kota havuzlarından en az iki incelemeci gerekir.', 'Council requires at least two reviewers from distinct agent families and quota pools.'),
    'council.no_report': ('Ajan bir rapor döndürmedi.', 'The agent did not return a report.'),
    'council.no_chair': ('Bulguları birleştirebilecek bir başkan kalmadı.', 'No chair could synthesize the findings.'),
    'council.independent': ('Bir yazar ve ondan bağımsız bir denetçi gerekir.', 'A write-capable reviewer and an independent auditor are required.'),
    'council.no_delivery': ('Yazar doğrulanmış bir teslimat üretmedi.', 'The writer did not produce a verified deliverable.'),
    'council.changed': ('Teslimatın özeti kayıtla eşleşmiyor.', 'The deliverable digest differs from the capture record.'),
    'council.base_mismatch': ('Teslimatın başlangıç commit’i konsül kaydıyla eşleşmiyor. Teslimatı elle inceleyin.', 'The delivery is based on a different commit from the council record. Review it manually.'),
    'council.incomplete_diff': ('Teslimattan dışlanan dosyalar var. Teslimatı elle inceleyin.', 'Files were excluded from the deliverable. Review it manually.'),
    'council.large_diff': ('Fark 64 KiB sınırını aşıyor. Teslimatı elle inceleyin.', 'The diff exceeds 64 KiB. Review the deliverable manually.'),
    'council.binary': ('Teslimat ikili veri içeriyor. Teslimatı elle inceleyin.', 'The deliverable contains binary data. Review it manually.'),
    'council.roles': ('Başkan / yazar / denetçi', 'Chair / writer / auditor'),
    'council.json_help': ('Sonucu JSON biçiminde gösterin.', 'Emit machine-readable JSON output.'),
    'council.no_audit': ('Bağımsız denetim tamamlanamadı. Teslimatı elle inceleyin.', 'No independent auditor completed the audit. Review the deliverable manually.'),
    'council.interrupted': ('Konsül çalışması kesildi.', 'Council execution was interrupted.'),
    'signin.pending': ('Giriş bekleniyor.', 'Sign-in is pending.'),
    'signin.panel_required': ('Eşleştirilmiş panelde Agents → account → Sign in adımlarından devam edin.', 'Continue in the paired panel: Agents → account → Sign in.'),
    'signin.verified': ('Oturum açıldı ve doğrulandı.', 'Signed in and verified.'),
    'signin.sign_in_required': ('Oturum açılamadı. Hesabı kontrol edip tekrar deneyin.', 'Sign-in could not be verified. Check the account and try again.'),
    'signin.billing_unverified': ('Oturum açıldı. Ajanı kullanmadan önce aboneliğinizi ve ücretli ek kullanım ayarını doğrulayın.', 'Signed in. Verify your subscription and paid overage setting before using this agent.'),
    'signin.paid_session': ('Bu oturum ücretli faturalandırma kullanıyor. Abonelik hesabınızla oturum açıp tekrar doğrulayın.', 'This session uses paid billing. Sign in with a subscription account and verify again.'),
    'signin.routing_policy': ('Hesap doğrulandı ancak geçerli yönlendirme politikası bu ajanı kapsamıyor.', 'The account is verified, but the current routing policy excludes this agent.'),
    'signin.not_allowed': ('Hesap doğrulandı ancak bu ajan için yönlendirme izni kapalı.', 'The account is verified, but routing is disabled for this agent.'),
    'signin.verification_failed': ('Oturum doğrulanamadı. Hesabı kontrol edip yeniden deneyin.', 'Sign-in verification failed. Check the account and try again.'),
    'signin.verification_timeout': ('Doğrulama zaman aşımına uğradı. Biraz sonra tekrar deneyin.', 'Verification timed out. Try again in a moment.'),
    'signin.signin_failed': ('Oturum açılamadı. Resmî uygulamada tekrar deneyin.', 'Sign-in failed. Try again in the official application.'),
    'signin.busy': ('Bu profil için zaten bir giriş işlemi sürüyor. Bitince tekrar deneyin.', 'A sign-in is already running for this profile. Try again when it finishes.'),
    'signin.invalid_format': ('Kod biçimi geçersiz. Kodu boşluksuz girin. Claude kodunda # varsa iki kısmı da kopyalayın.', 'Invalid code format. Remove spaces. If Claude shows a #, copy both parts including the separator.'),
    'signin.code_rejected': ('Kod kabul edilmedi veya bu akış artık kod alamıyor. Yeni giriş başlatın.', 'The code was rejected or this flow can no longer accept a code. Start a new sign-in.'),
    'signin.cli_missing': ('Resmî giriş aracı başlatılamadı. Kurulumu kontrol edin.', 'The official sign-in CLI could not start. Check its installation.'),
    'signin.flow_expired': ('Giriş süresi doldu. Yeni bir giriş başlatın.', 'The sign-in flow expired. Start a new sign-in.'),
    'signin.unknown_profile': ('Ajan profili bulunamadı. Ajan ayarlarını yenileyin.', 'The agent profile was not found. Refresh agent setup.'),
    'agent.reason.install': ('Ajanı bu bilgisayara kurun.', 'Install the agent on this computer.'),
    'agent.reason.api_key_required': ('Bu sağlayıcı için sunucuda bir API anahtarı ortam değişkeni tanımlayın.',
                                      'Set an API key environment variable on the host for this provider.'),
    'agent.reason.signin': ('Ajanın resmî uygulamasında oturum açın.', 'Sign in through the agent’s official application.'),
    'agent.reason.verify': ('Ajan hesabını doğrulayın.', 'Verify the agent account.'),
    'agent.reason.billing_verify': ('Aboneliğinizi ve ücretli ek kullanım ayarınızı kontrol edin, ardından tekrar doğrulayın.',
                                    'Check your subscription and paid overage setting, then verify again.'),
    'agent.reason.billing': ('Aboneliğinizi ve ücretli ek kullanım ayarını doğrulayın.', 'Verify your subscription and paid overage setting.'),
    'agent.reason.routing': ('Bu proje için ajana yönlendirmeye izin verin.', 'Allow this agent for the selected project.'),
    'agent.reason.quota': ('Güncel kota bilgisini yenileyin.', 'Refresh quota information.'),
    'agent.reason.ready': ('Ajan kullanıma hazır.', 'The agent is ready.'),
    'agent.reason.quota_unknown': ('Kota henüz bilinmiyor. Güncel kota bilgisini yenileyin.', 'Quota is unknown. Refresh quota information.'),
    'agent.reason.quota_stale': ('Son kota bilgisi eskidi. Kotayı yenileyin.', 'The last quota reading is stale. Refresh quota information.'),
    'agent.reason.quota_exhausted': ('Paylaşılan kota tükendi. Kota sıfırlanana kadar bekleyin.', 'The shared quota is exhausted. Wait for it to reset.'),
    'agent.reason.quota_reserved': ('Kalan kota kritik işler için ayrıldı.', 'The remaining quota is reserved for critical jobs.'),
    'agent.reason.quota_below_threshold': ('Kullanılabilir kota %{usable}, sert kota eşiği %{threshold}.', 'Usable quota is {usable}%, below the {threshold}% hard threshold.'),
    'agent.reason.explicit_only': ('Bu ajanı kullanmak için doğrudan seçin.', 'Select this agent explicitly to use it.'),
    'agent.reason.account_excluded': ('Ayarlar’da adlandırılmış hesaplar için yönlendirmeye izin verin.', 'Enable routing to named accounts in Settings.'),
    'agent.reason.routing_policy': ('Geçerli yönlendirme politikası bu ajanı kapsamıyor.', 'The current routing policy excludes this agent.'),
    'agent.reason.unsupported_capability': ('Ajan bu iş türünü desteklemiyor.', 'This agent does not support this kind of work.'),
    'agent.reason.settings_named': ('Çakışan yerel ajan ayarı: {settings}. Temiz bir profil oluşturun.', 'Conflicting local agent setting: {settings}. Create a clean profile.'),
    'agent.reason.settings_override': ('Yerel ajan ayarları çakışıyor. Temiz bir profil oluşturun.', 'Local agent settings conflict. Create a clean profile.'),
    'agent.reason.disabled': ('Bu ajan kapalı.', 'This agent is turned off.'),
    'agent.reason.provider_offline': ('Ajan çevrimdışı. Yeniden erişilebilir olduğunda kotayı yenileyin.', 'The agent is offline. Refresh quota when it becomes available.'),
    'agent.reason.discovery_only': ('Oksoko ajanı buldu ancak henüz çalıştıramıyor.', 'Oksoko found the agent but cannot run it yet.'),
    'agent.reason.unknown_profile': ('Ajan profili bulunamadı.', 'The agent profile was not found.'),
    'agent.reason.provider_unavailable': ('Ajan şu anda kullanılamıyor.', 'The agent is currently unavailable.'),
    'agent.help.opencode': ('Sunucuda opencode models ile ücretsiz bir OpenCode modelinin listelendiğini kontrol edin, ardından yeniden doğrulayın.', 'On the host, run opencode models and check that a free OpenCode model is listed, then verify again.'),
    'agent.help.qwen': ('Sunucuda Qwen Code’u açın ve Qwen OAuth ile giriş yapın. Sonra panelde yeniden doğrulayın.', 'Open Qwen Code on the host and sign in with Qwen OAuth. Then verify again in the panel.'),
    'agent.help.gemini': ('Sunucuda Gemini CLI’ı açın ve Google hesabınızla giriş yapın. Sonra panelde yeniden doğrulayın.', 'Open Gemini CLI on the host and sign in with your Google account. Then verify again in the panel.'),
    'agent.help.aider': ('Aider için Oksoko bağdaştırıcısında yerel veya ücretsiz bir model ve erişim denetimi yapılandırın.', 'Configure a local or free model and an access probe in the Oksoko Aider adapter.'),
    'error.config_newer': ('Yapılandırmayı daha yeni bir Oksoko yazdı. Paneli yeni sürümle yeniden başlatın.', 'A newer Oksoko wrote this configuration. Restart the panel with the newer version.'),
    'telegram.service.unknown': ('Telegram botunun hizmet durumu alınamadı.', 'The Telegram bot service status is unavailable.'),
    'telegram.service.lock_check': ('Telegram botunun kilidi güvenli biçimde denetlenemedi.', 'The Telegram bot lock could not be safely checked.'),
    'telegram.service.running': ('Oksoko Telegram botu çalışıyor.', 'The Oksoko Telegram bot is running.'),
    'telegram.service.pairing': ('Telegram eşleştirmesi güncellemeleri alıyor.', 'Telegram pairing is receiving updates.'),
    'telegram.service.lock_held': ('Telegram botunun kilidi başka bir işlemde.', 'Another process holds the Telegram bot lock.'),
    'telegram.service.starting': ('Oksoko Telegram botu başlatılıyor.', 'The Oksoko Telegram bot is starting.'),
    'telegram.service.stopped': ('Telegram botu durdu.', 'The Telegram bot is stopped.'),
    'telegram.service.other_start': ('Telegram botunu başka bir denetleyici başlatıyor.', 'Another controller is starting the Telegram bot.'),
    'telegram.service.start_failed': ('Oksoko Telegram botu başlatılamadı.', 'Could not start the Oksoko Telegram bot.'),
    'telegram.service.exited': ('Telegram botu kapandı veya kilidini alamadı.', 'The Telegram bot exited or could not acquire its lock.'),
    'telegram.service.stop_failed': ('Oksoko Telegram botu durdurulamadı.', 'Could not stop the Oksoko Telegram bot.'),
    'telegram.no_changes_next': ('İstediğiniz değişikliği daha açık tarif ederek görevi yeniden gönderebilirsiniz.',
                                 'You can send the task again with a clearer description of the change you want.'),
    'error.panel_busy': ('Panel meşgul. Birkaç saniye sonra tekrar deneyin.', 'The panel is busy. Try again in a few seconds.'),
    'error.quota_method': ('Kotayı görüntülemek için GET, yenilemek için POST kullanın.', 'View quota with GET or refresh it with POST.'),
    'error.logout_save': ('Oksoko çıkış işlemini kaydedemedi. Panel depolama alanı kullanılabilir olduğunda tekrar deneyin.', 'Oksoko could not save the sign-out. Retry when panel storage is available.'),
    'error.pair_invalid': ('Eşleştirme kodu geçersiz veya süresi dolmuş. Oksoko’nun çalıştığı bilgisayardan yeni kod alın.', 'This pairing code is invalid or expired. Get a new code from the computer running Oksoko.'),
    'error.pair_limited': ('Çok fazla kod denendi. Biraz bekleyip yeniden deneyin.', 'Too many pairing codes were tried. Wait before trying again.'),
    'error.telegram_start': ('Telegram botu başlatılamadı. Telegram ayarlarında bot bağlantısını kontrol edip tekrar deneyin.', 'The Telegram bot could not start. Check the bot connection in Telegram settings, then try again.'),
    'error.telegram_action': ('Telegram işlemi tamamlanamadı. Ayarları ve bot bağlantısını kontrol edin.', 'The Telegram action could not be completed. Check the settings and bot connection.'),
    'error.memory_conflict': ('Bellek kaydı değişti. Güncel kaydı açıp tekrar deneyin.',
                              'The memory entry changed. Reload it before trying again.'),
    'error.onboarding_changed': ('Planı inceledikten sonra ayarlar değişti. Güncel planı inceleyip yeniden onaylayın.',
                                 'Settings changed after you reviewed the plan. Review the updated plan and approve it again.'),
    'setup.title': ('İlk kurulum', 'First-run setup'),
    'setup.ready': ('Oksoko kullanıma hazır.', 'Oksoko is ready to use.'),
    'setup.pending': ('Kurulumu tamamlamak için aşağıdaki adımları izleyin.', 'Follow the steps below to finish setup.'),
    'setup.system_ready': ('Sistem hazır ({platform}, Python {version}).', 'System ready ({platform}, Python {version}).'),
    'setup.system_pending': ('Python 3.11 veya üstü gerekiyor. Bu sistemdeki sürüm {version}.', 'Python 3.11 or later is required. This system has version {version}.'),
    'setup.providers': ('Yardımcılar', 'Assistants'),
    'setup.provider.claude': ('Claude', 'Claude'),
    'setup.provider.codex': ('Codex', 'Codex'),
    'setup.provider.agy': ('Antigravity', 'Antigravity'),
    'setup.provider.local': ('Yerel model / Ollama', 'Local model / Ollama'),
    'setup.ollama_discover': ('Ollama modellerini bulun', 'Find Ollama models'),
    'setup.ollama_model': ('Yerel Ollama modeli', 'Local Ollama model'),
    'setup.ollama_select': ('Model seçin', 'Choose a model'),
    'setup.ollama_loading': ('Yerel modeller aranıyor…', 'Looking for local models…'),
    'setup.ollama_empty': ('Yerel Ollama modeli bulunamadı.', 'No local Ollama models found.'),
    'setup.ollama_unavailable': ('Yerel Ollama model listesine erişilemedi.', 'Could not read the local Ollama model list.'),
    'setup.ollama_unconfigured': ('Bu proje için etkin bir sağlayıcı gerekiyor', 'Requires an enabled provider for this project'),
    'setup.ollama_over_budget': ('Bellek sınırını aşıyor', 'Exceeds the memory budget'),
    'setup.ollama_fit_unknown': ('Belleğe sığıp sığmadığı bilinmiyor', 'Memory fit unknown'),
    'setup.ollama_memory': ('Yaklaşık {size} GiB', 'About {size} GiB'),
    'setup.provider_status': ('{name} · {status}', '{name} · {status}'),
    'setup.status.missing': ('Bulunamadı', 'Not found'),
    'setup.status.unconfigured': ('Bulundu, ayar gerekiyor', 'Found, needs configuration'),
    'setup.status.unchecked': ('Bulundu, henüz denetlenmedi', 'Found, pending verification'),
    'setup.status.sign_in': ('Oturum açmanız gerekiyor', 'Sign-in required'),
    'setup.status.blocked': ('Mevcut ayarlarla kullanılamıyor', 'Unavailable with current settings'),
    'setup.status.ready': ('Hazır', 'Ready'),
    'setup.check_providers': ('Yardımcıları denetleyin', 'Check assistants'),
    'setup.checking_providers': ('Yardımcılar denetleniyor…', 'Checking assistants…'),
    'setup.provider_timeout': ('Denetim zaman aşımına uğradı. Yeniden deneyin.', 'The check timed out. Try again.'),
    'setup.workspace_ready': ('İlk çalışma alanınız hazır.', 'Your first workspace is ready.'),
    'setup.workspace_pending': ('İlk çalışma alanını oluşturun.', 'Create your first workspace.'),
    'setup.folder': ('Klasör', 'Folder'),
    'setup.folder_help': ('Projeler klasöründeki mevcut bir klasörün adını veya yolunu girin. Örnek olarak web-sitem yazabilirsiniz.', 'Enter the name or path of an existing folder inside your projects folder, such as my-site.'),
    'setup.workspace_type': ('Çalışma alanı türü', 'Workspace type'),
    'setup.workspace.development': ('Geliştirme', 'Development'),
    'setup.workspace.research': ('Araştırma', 'Research'),
    'setup.workspace.social_media': ('Sosyal medya', 'Social Media'),
    'setup.workspace.general_chat': ('Genel sohbet', 'General Chat'),
    'setup.create_workspace': ('Çalışma alanı oluşturun', 'Create workspace'),
    'setup.telegram_title': ('Telegram kurulumu', 'Telegram setup'),
    'setup.telegram_ready': ('Telegram ayarları kayıtlı.', 'Telegram settings are saved.'),
    'setup.telegram_pending': ('Telegram kurulumu bekliyor.', 'Telegram setup is pending.'),
    'setup.telegram_notice': ('Telegram bot sohbetleri uçtan uca şifrelenmez. Hassas bilgileri göndermekten kaçın.', 'Telegram bot chats are not end-to-end encrypted. Avoid sending sensitive information.'),
    'setup.telegram_token': ('Bot anahtarı', 'Bot token'),
    'setup.telegram_token_help': ('Telegram’da @BotFather ile bir bot oluşturun ve verdiği anahtarı buraya girin.', 'Create a bot with @BotFather in Telegram and enter the token it gives you.'),
    'setup.telegram_users': ('İzin verilen Telegram kullanıcı kimlikleri', 'Allowed Telegram user IDs'),
    'setup.telegram_users_help': ('Sayısal kimlikleri virgülle ayırın. İlk kimlik bot sahibine aittir.', 'Separate numeric IDs with commas. The first ID belongs to the bot owner.'),
    'setup.telegram_check': ('Bağlantıyı denetleyin', 'Check connection'),
    'setup.telegram_checking': ('Telegram bağlantısı denetleniyor…', 'Checking the Telegram connection…'),
    'setup.telegram_connected': ('Telegram bağlantısı doğrulandı. Bildirimi onaylayıp ayarları kaydedin.', 'Telegram connection verified. Acknowledge the notice and save your settings.'),
    'setup.telegram_acknowledge': ('Şifreleme bildirimini okudum.', 'I’ve read the encryption notice.'),
    'setup.telegram_save': ('Telegram ayarlarını kaydedin', 'Save Telegram settings'),
    'setup.telegram_saving': ('Bağlantı doğrulanıyor ve ayarlar kaydediliyor…', 'Verifying the connection and saving settings…'),
    'setup.telegram_saved': ('Telegram ayarları kaydedildi. Ayarları uygulamak için botu başlatın veya yeniden başlatın.', 'Telegram settings saved. Start or restart the bot to apply them.'),
    'error.setup_request': ('Kurulum isteği geçersiz.', 'The setup request is invalid.'),
    'error.install_manual': ('Bu araç burada panelden kurulamıyor. Resmi kurulum sayfasını kullanın.', 'This tool cannot be installed from the panel here. Use the official installation page.'),
    'error.install_confirm': ('Kurmadan önce kurulumu onaylayın.', 'Confirm the installation before installing.'),
    'error.install_busy': ('Başka bir kurulum sürüyor. Bitince yeniden deneyin.', 'Another installation is running. Try again when it finishes.'),
    'error.setup_read_only': ('Salt okunur erişimle ayarlar değiştirilemez.', 'Read-only access cannot change settings.'),
    'error.setup_folder': ('Projeler klasörünün içinde kullanılabilir bir klasör seçin.', 'Choose an available folder inside your projects folder.'),
    'error.setup_workspace_exists': ('İlk çalışma alanı zaten var.', 'The first workspace already exists.'),
    'error.setup_telegram_token': ('BotFather’dan aldığınız geçerli bir bot anahtarı girin.', 'Enter a valid bot token from BotFather.'),
    'error.setup_telegram_users': ('En az bir geçerli, pozitif tam sayı kullanıcı kimliği girin.', 'Enter at least one valid positive integer user ID.'),
    'error.setup_telegram_acknowledge': ('Kaydetmeden önce şifreleme bildirimini onaylayın.', 'Acknowledge the encryption notice before saving.'),
    'error.setup_telegram_busy': ('Bir Telegram denetimi sürüyor. Biraz sonra yeniden deneyin.', 'A Telegram check is in progress. Try again shortly.'),
    'error.setup_telegram_timeout': ('Telegram zamanında yanıt vermedi. Yeniden deneyin.', 'Telegram did not respond in time. Try again.'),
    'error.setup_telegram_connection': ('Telegram bağlantısı doğrulanamadı. Bot anahtarınızı ve bağlantınızı denetleyin.', 'Could not verify the Telegram connection. Check your bot token and connection.'),
    'error.setup_telegram_save': ('Telegram ayarları kaydedilemedi.', 'Could not save Telegram settings.'),
    'ui.language': ('Dil', 'Language'),
    'ui.mode': ('Panel görünümü', 'Panel view'),
    'ui.simple': ('Basit', 'Simple'),
    'ui.expert': ('Uzman', 'Expert'),
    'panel.enable_js': ('Sohbeti açmak için JavaScript’i etkinleştirin.', 'Enable JavaScript to open chat.'),
    'panel.unlock_chat': ('Sohbetin kilidini açın', 'Unlock chat'),
    'panel.access_key': ('Erişim anahtarı', 'Access key'),
    'panel.access_help': ('Terminalde oksoko web komutunun gösterdiği dosyadaki anahtarı girin.', 'Enter the key from the file shown by the oksoko web command.'),
    'panel.unlock': ('Kilidi açın', 'Unlock'),
    'panel.checking_access': ('Erişim denetleniyor…', 'Checking access…'),
    'panel.menu': ('Menü', 'Menu'),
    'panel.close_menu': ('Menüyü kapatın', 'Close menu'),
    'panel.new_chat': ('Yeni sohbet', 'New chat'),
    'panel.sidebar': ('Oksoko menüsü', 'Oksoko menu'),
    'panel.jobs': ('İşler', 'Jobs'),
    'panel.history': ('Sohbet geçmişi', 'Chat history'),
    'panel.refresh_history': ('Sohbet geçmişini yenileyin', 'Refresh chat history'),
    'panel.refresh': ('Yenileyin', 'Refresh'),
    'panel.settings': ('Ayarlar', 'Settings'),
    'panel.chat': ('Sohbet', 'Chat'),
    'panel.welcome': ('Bugün ne konuşalım?', 'What shall we talk about today?'),
    'panel.welcome_help': ('Aklınızdakini kendi kelimelerinizle yazın.', 'Write what’s on your mind in your own words.'),
    'panel.messages': ('Sohbet mesajları', 'Chat messages'),
    'panel.chat_jobs': ('Bu sohbetteki işler', 'Jobs in this chat'),
    'panel.your_message': ('Mesajın', 'Your message'),
    'panel.draft': ('Oksoko’ya yazın…', 'Message Oksoko…'),
    'panel.start_work': ('İş verin', 'Assign work'),
    'panel.send': ('Gönderin', 'Send'),
    'panel.examples': ('Sohbet örnekleri', 'Chat examples'),
    'panel.message_example': ('Mesaj yazmama yardım edin', 'Help me write a message'),
    'panel.message_prompt': ('Bir buluşmayı ertelemek için kısa ve kibar bir mesaj yazmama yardım edin.', 'Help me write a short, polite message to postpone a meeting.'),
    'panel.weekend_example': ('Hafta sonunu planlayalım', 'Let’s plan the weekend'),
    'panel.weekend_prompt': ('Hafta sonu için dinlenmeye de zaman bırakan bir plan yapmama yardım edin.', 'Help me plan a weekend with time to rest.'),
    'panel.new_job': ('Yeni iş', 'New job'),
    'panel.services': ('Sohbet hizmetleri', 'Chat services'),
    'panel.refresh_status': ('Durumu yenileyin', 'Refresh status'),
    'panel.projects': ('Projeler', 'Projects'),
    'panel.open_projects': ('Proje panelini açın', 'Open project panel'),
    'panel.access': ('Erişim', 'Access'),
    'panel.lock': ('Kilitle', 'Lock'),
    'panel.back_to_chat': ('Sohbete dönün', 'Back to chat'),
    'panel.assign': ('Oksoko’ya iş verin', 'Assign work to Oksoko'),
    'panel.work_prompt': ('Ne yapılmasını istiyorsunuz?', 'What would you like done?'),
    'panel.work_example': ('Örneğin iki yaklaşımı karşılaştırın ve bir rapor hazırlayın.', 'For example, compare two approaches and write a report.'),
    'panel.workflow': ('Çalışma biçimi', 'Workflow'),
    'panel.optional_folder': ('Proje veya klasör (isteğe bağlı)', 'Project or folder (optional)'),
    'panel.no_folder': ('Klasör seçmeden devam edin', 'Continue without a folder'),
    'panel.parent_folder': ('Üst klasör', 'Parent folder'),
    'panel.subfolders': ('Alt klasörler', 'Subfolders'),
    'panel.run_time': ('Çalışma zamanı (bu cihazın saati)', 'Run time (this device’s local time)'),
    'panel.optional_file': ('Dosya ekleyin (isteğe bağlı)', 'Attach a file (optional)'),
    'panel.remove': ('Kaldırın', 'Remove'),
    'panel.attachment_help': ('Metin dosyası veya 2 MB’a kadar PNG, JPEG, WebP.', 'Text file or a PNG, JPEG, or WebP image up to 2 MB.'),
    'panel.cancel': ('Vazgeçin', 'Cancel'),
    'panel.start_job': ('İşi başlatın', 'Start job'),
    'panel.loading': ('Yükleniyor…', 'Loading…'),
    'panel.empty_chat_history': ('Henüz kayıtlı sohbet yok.', 'No saved chats yet.'),
    'panel.you': ('Siz', 'You'),
    'panel.opening_chat': ('Sohbet açılıyor…', 'Opening chat…'),
    'panel.awaiting_reply': ('Yanıt bekleniyor…', 'Waiting for a reply…'),
    'panel.other_chat_waiting': ('Başka bir sohbet yanıt bekliyor…', 'Another chat is waiting for a reply…'),
    'panel.setup_chat': ('Sohbet için önce bir hizmet kurulmalı.', 'Set up a service to use chat.'),
    'panel.chat_ready': ('Kullanılacak hizmetler yapılandırıldı. Oksoko ilk mesajda bağlantıyı kontrol eder.', 'Chat services are configured. Oksoko checks the connection when you send your first message.'),
    'panel.chat_sign_in': ('Sohbet için önce Oksoko’nun kurulu olduğu cihazda bir yapay zekâ hizmetine giriş yapılmalı.', 'Sign in to an AI service on the device running Oksoko to use chat.'),
    'panel.checking_status': ('Durum denetleniyor…', 'Checking status…'),
    'panel.job': ('İş', 'Job'),
    'panel.progress': ('İlerleme', 'Progress'),
    'panel.show_result': ('Sonucu gösterin', 'Show result'),
    'panel.verification': ('Sonuç kontrolü', 'Verification'),
    'panel.passed': ('Karşılandı', 'Passed'),
    'panel.failed_check': ('Eksik', 'Missing'),
    'panel.unverified': ('Doğrulanmadı', 'Unverified'),
    'panel.agent_details': ('Ajan ve kota ayrıntıları', 'Agent and quota details'),
    'panel.resume': ('Kota varsa sürdürün', 'Resume if quota is available'),
    'panel.stop': ('Durdurun', 'Stop'),
    'panel.share': ('Telegram’da paylaşın', 'Share on Telegram'),
    'panel.share_sent': ('Telegram’a gönderildi.', 'Sent to Telegram.'),
    'panel.share_unknown': ('Gönderimin sonucu bekleniyor veya doğrulanamadı.', 'Delivery is pending or could not be verified.'),
    'panel.accept_result': ('Sonuç uygun', 'Accept result'),
    'panel.reject_result': ('Sonuç eksik', 'Mark result incomplete'),
    'panel.accepted_result': ('Sonucu uygun buldunuz.', 'You accepted the result.'),
    'panel.rejected_result': ('Sonucu eksik olarak işaretlediniz.', 'You marked the result incomplete.'),
    'panel.open_chat': ('Sohbeti açın', 'Open chat'),
    'panel.no_jobs': ('Henüz iş yok.', 'No jobs yet.'),
    'panel.no_open_jobs': ('Açık iş yok.', 'No open jobs.'),
    'panel.open_job_count': ('Açık iş sayısı {count}', 'Open jobs {count}'),
    'access.readonly_notice': (
        'Salt okunur: bu ajan dosyaları değiştiremez, ancak hesabınızın okuyabildiği diğer dosyaları okuyabilir.',
        'Read-only: this agent cannot change files, but it can read other files your account can read.',
    ),
    'panel.folder_read_only': (
        'Salt okunur: bu ajan dosyaları değiştiremez, ancak hesabınızın okuyabildiği diğer dosyaları okuyabilir.',
        'Read-only: this agent cannot change files, but it can read other files your account can read.',
    ),
    'panel.current_folder': ('Bu klasör', 'This folder'),
    'panel.no_folders': ('Sunucudaki proje klasörleri listesi boş.', 'No project folders are available on this server.'),
    'panel.folder': ('Klasör', 'Folder'),
    'panel.reply_received': ('Yanıt geldi.', 'Reply received.'),
    'panel.projects_title': ('Projeler · Oksoko', 'Projects · Oksoko'),
    'panel.open_panel': ('Paneli açın', 'Open panel'),
    'panel.project': ('Proje', 'Project'),
    'panel.starting_agent': ('Başlangıç ajanı', 'Starting agent'),
    'panel.read_only_job': ('Tek ajanla salt okunur iş', 'Read-only job with one agent'),
    'panel.project_prompt': ('Oksoko neyi incelesin?', 'What should Oksoko inspect?'),
    'panel.queue_job': ('İşi sıraya alın', 'Queue job'),
    'panel.queue_help': (
        'Salt okunur: bu ajan dosyaları değiştiremez, ancak hesabınızın okuyabildiği diğer dosyaları okuyabilir. Her ajan denemesi en fazla 2 dakika sürer. Panel sunucusu durduğunda sıradaki işler silinir.',
        'Read-only: this agent cannot change files, but it can read other files your account can read. Each agent attempt lasts up to 2 minutes. The panel discards queued jobs when it stops.',
    ),
    'panel.project_jobs': ('Proje işleri', 'Project jobs'),
    'panel.quotas': ('Ajan kotaları', 'Agent quotas'),
    'panel.update': ('Güncelleyin', 'Update'),
    'update.available': ('Oksoko {version} hazır', 'Oksoko {version} is available'),
    'update.instructions': ('Güncelleme adımları', 'View update instructions'),
    'update.continue': ('Devam edin ve gönderin', 'Continue and submit'),
    'update.pending': ('Güncelleme henüz uygulanmadı. Taslağınız formda duruyor. Paneli yeniden başlatmadan veya yeniden bağlanmadan önce taslağınızın bir kopyasını alın.', 'The update still needs to be applied. Your draft is still in the form. Save a copy before restarting or reconnecting to the Panel.'),
    'update.local': ('Sıradaki ve çalışan işler bitince Oksoko’nun kurulu olduğu cihazda resmi güncelleme adımlarını izleyin.', 'Let queued and running jobs finish, then follow the official update guide on the Oksoko host.'),
    'update.manual': ('Bu kurulum için yerel güncelleyici desteği yok. Sıradaki ve çalışan işler bitince kurulum sahibi resmi kılavuzu izlemeli.', 'This installation requires a manual update. Let queued and running jobs finish, then have the installation owner follow the official guide.'),
    'update.supervisor': ('Paneli systemd veya başka bir hizmet yöneticisi başlatıyorsa kurulum sahibi hizmeti yeni sürümden başlatacak şekilde yönetmeli.', 'If systemd or another local supervisor starts the Panel, the installation owner must use that supervisor to run the new release.'),
    'update.guide': ('Resmi kurulum ve güncelleme kılavuzu', 'Official installation and update guide'),
    'update.release': ('Sürüm notları', 'Release notes'),
    'update.back': ('Taslağa dönün', 'Back to draft'),
    'error.update_request': ('Geçersiz güncelleme durumu isteği.', 'Invalid update status request.'),
    'error.update_apply': ('Güncelleme uygulanamadı. Sürüm durumunu yenileyin ve yeniden deneyin.',
                           'The update could not be applied. Refresh the release status and try again.'),
    'error.artifact_missing': ('Bu projede dosya kaydı bulunamadı.', 'Artifact registration was not found in this project.'),
    'error.compare_checkout': ('Yama karşılaştırması için boşta ve temiz bir Git çalışma kopyası gerekir.',
                               'Patch comparison requires an idle, clean Git checkout.'),
    'panel.last_observations': ('Kayıtlı son ölçümler gösteriliyor.', 'Showing the last saved observations.'),
    'panel.codex_quota_conflict': (
        'Aynı Codex hesabında kota ölçümleri farklı. Ajan seçiminde ortak havuzun düşük değeri esas alınır.',
        'Quota readings disagree for the same Codex account. Routing uses the lower shared-pool reading.',
    ),
    'panel.codex_quota_seat_scope_unverified': (
        'Farklı Codex koltuklarının kota ölçümleri çelişiyor. Ayrı kota havuzları doğrulanamadığı için '
        'yönlendirme bu ölçümleri birlikte değerlendirir ve kota engellerini uygular.',
        'Quota readings disagree across distinct Codex seats. Separate quota pools could not be verified, '
        'so routing groups the readings and enforces quota holds.',
    ),
    'panel.queue_counts': ('{running} çalışıyor · {queued} bekliyor veya engellendi', '{running} running · {queued} waiting or blocked'),
    'panel.project_empty': ('Bu projede henüz iş yok.', 'No jobs in this project yet.'),
    'panel.select_project': ('Proje işlerini görmek için bir proje seçin.', 'Select a project to see its jobs.'),
    'panel.next_attempt': ('Sonraki deneme {date}', 'Next attempt {date}'),
    'panel.remaining': ('{percent} kaldı', '{percent} remaining'),
    'panel.reset': ('Yenilenme {date}', 'Resets {date}'),
    'panel.no_agents': ('Ajan listesi boş.', 'No agents available.'),
    'panel.clock_skew': ('Kota ölçümlerinin saatinde tutarsızlık olabilir.', 'The quota observation times may be inconsistent.'),
    'panel.loading_quota': ('Kota bilgisi yükleniyor…', 'Loading quota information…'),
    'panel.empty_projects': ('Proje listesi boş. Projesiz iş başlatmak için sohbete dönün.', 'No projects are registered. Return to chat to start work without a project.'),
    'panel.no_projects': ('Proje eklenmemiş', 'No projects registered'),
    'panel.checking_quotas': ('Kotalar kontrol ediliyor…', 'Checking quotas…'),
    'panel.quotas_checked': ('Kota kontrolü tamamlandı.', 'Quota check complete.'),
    'panel.job_queued': ('İş sıraya alındı.', 'Job queued.'),
    'panel.job_kind': ('İş türü', 'Job type'),
    'panel.write_job': ('Değişiklik yapsın', 'Make changes'),
    'panel.write_help': (
        'Ajan projenizin ayrı bir kopyasında çalışır (en fazla 30 dakika), ancak hesabınızın okuyabildiği diğer dosyaları da okuyabilir. Proje dosyalarınız, değişikliği aşağıdan inceleyip uygulayana kadar aynı kalır.',
        'The agent works in a separate copy of the project (up to 30 minutes), but it can still read other files your account can read. Your project files stay unchanged until you review and apply the change below.',
    ),
    'panel.write_prompt': ('Oksoko neyi değiştirsin?', 'What should Oksoko change?'),
    'panel.write_confirm': ('Bu iş projenizin ayrı bir kopyasında dosya değiştirecek. Sıraya alınsın mı?', 'This job will change files in a separate copy of the project. Queue it?'),
    'panel.write_badge': ('değişiklik', 'change'),
    'panel.deliverables': ('Bekleyen değişiklikler', 'Pending changes'),
    'panel.deliverables_empty': ('Uygulanmayı bekleyen değişiklik yok.', 'No changes are waiting to be applied.'),
    'panel.deliverable_files': ('{count} dosya · {added} yeni · {modified} değişti · {deleted} silindi', '{count} files · {added} added · {modified} modified · {deleted} deleted'),
    'panel.deliverable_skipped': ('Hassas olduğu için dışarıda bırakılan dosyalar: {files}', 'Files left out as sensitive: {files}'),
    'panel.deliverable_preview': ('Değişiklikleri satır satır gösterin', 'Show line-by-line changes'),
    'panel.deliverable_preview_loading': ('Önizleme yükleniyor…', 'Loading preview…'),
    'panel.deliverable_preview_binary': ('Önizleme gösterilemiyor: yama ikili veya metin değil.', 'No preview: the patch is binary or not text.'),
    'panel.deliverable_preview_truncated': ('Büyük yama. Önizleme en çok {bytes} bayt ve {lines} satır içerir.', 'Large patch. Preview is limited to {bytes} bytes and {lines} lines.'),
    'panel.deliverable_preview_empty': ('Yama boş.', 'The patch is empty.'),
    'panel.deliverable_preview_mismatch': ('Önizleme bu teslimatla eşleşmiyor; liste yenileniyor.', 'The preview does not match this delivery; refreshing the list.'),
    'panel.deliverable_apply': ('Projeye uygulayın', 'Apply to project'),
    'panel.deliverable_apply_confirm': ('Bu {count} dosyalık değişiklik projeye uygulanacak. Devam edilsin mi?', 'This change to {count} files will be applied to the project. Continue?'),
    'panel.deliverable_applied': ('{count} dosya projeye uygulandı.', '{count} files applied to the project.'),
    'panel.deliverable_done': ('Uygulandı', 'Applied'),
    'panel.deliverable_unfinished': ('Ajanın süresi doldu; bu değişiklikler yarım kalmış olabilir.', 'The agent ran out of time. These changes may be incomplete.'),
    'panel.deliverable_unverified': ('Doğrulanamadı; uygulanamaz.', 'Could not be verified; cannot be applied.'),
    'panel.eligible_agents': ('Uygun ajanlar', 'Eligible agents'),
    'panel.routing_policy': ('Yönlendirme politikası', 'Routing policy'),
    'panel.quota_pool': ('Kota havuzu', 'Quota pool'),
    'panel.no_windows': ('Kayıtlı kota penceresi yok.', 'No quota windows recorded.'),
    'panel.expert_details': ('Uzman ayrıntıları', 'Expert details'),
    'panel.execution_details': ('Yürütme ayrıntıları', 'Execution details'),
    'panel.who_did_the_work': ('İşi kim yaptı?', 'Who did the work?'),
    'panel.attribution_unknown': ('Bilinmiyor', 'Unknown'),
    'panel.reported_input_tokens': ('Bildirilen girdi token sayısı', 'Reported input tokens'),
    'panel.reported_cached_input_tokens': ('Girdi içinde önbellekten okunan', 'Cached portion of input'),
    'panel.cache_read': ('Ayrı önbellek okuması', 'Separate cache reads'),
    'panel.cache_write': ('Ayrı önbellek yazımı', 'Separate cache writes'),
    'panel.reported_output_tokens': ('Bildirilen çıktı token sayısı', 'Reported output tokens'),
    'panel.quota_before': ('Denemeden önceki hesap kotası gözlemi', 'Account quota observation before the attempt'),
    'panel.quota_after': ('Denemeden sonraki hesap kotası gözlemi', 'Account quota observation after the attempt'),
    'panel.coordinator': ('Koordinatör', 'Coordinator'),
    'panel.agent_profile': ('Ajan profili', 'Agent profile'),
    'panel.attribution_unavailable': ('Bilgi yok', 'Unavailable'),
    'panel.model': ('Model', 'Model'),
    'panel.effort': ('Akıl yürütme düzeyi', 'Reasoning effort'),
    'panel.seconds': ('{value} sn', '{value} s'),
    'panel.tokens': ('{value} token', '{value} tokens'),
    'panel.tokens_unavailable': ('Token kullanımı bilinmiyor', 'Token usage unknown'),
    'panel.launched_attempts': ('Başlatılan denemeler', 'Launched attempts'),
    'panel.no_launched_attempts': ('Başlatıldığı doğrulanan deneme kaydı yok.', 'No confirmed launches recorded.'),
    'panel.attempt_number': ('Deneme {number}', 'Attempt {number}'),
    'panel.attempt_retry': ('Yeniden deneme', 'Retry'),
    'panel.retry_provider_switch': ('Ajan profili değişikliğiyle yeniden deneme', 'Retry with a different agent profile'),
    'panel.cached_account_quota': ('Önbellekteki hesap kotası', 'Cached account quota'),
    'panel.quota_observed': ('Ölçüm {date}', 'Observed {date}'),
    'panel.remaining_unavailable': ('Kalan kota bilinmiyor', 'Remaining quota unknown'),
    'panel.recorded_reset': ('Kayıtlı yenilenme {date}', 'Recorded reset {date}'),
    'panel.reset_unavailable': ('Yenilenme zamanı bilinmiyor', 'Reset time unknown'),
    'status.launch_uncertain': ('Deneme sonucu belirsiz', 'Attempt outcome uncertain'),
    'panel.quota_points': ('Hesap kotasında {value} yüzde puanlık düşüş gözlendi', 'Account quota fell by an observed {value} percentage points'),
    'workflow.analysis': ('Analiz ekibi', 'Analysis team'),
    'workflow.auto': ('Oksoko seçsin', 'Let Oksoko choose'),
    'workflow.council': ('Farklı görüşleri topla', 'Gather different perspectives'),
    'workflow.court': ('Yanıtı bağımsız değerlendir', 'Review an answer independently'),
    'workflow.tournament': ('İki çözümü karşılaştırın', 'Compare two solutions'),
    'workflow.shadow': ('Riskleri gözden geçirin', 'Review risks'),
    'workflow.autopilot': ('Daha sonrası için planlayın', 'Schedule for later'),
    'workflow.analysis_help': ('Oksoko isteğinizi planlar, alt görevleri dağıtır ve tek sonuç sunar.', 'Oksoko plans the request, assigns subtasks, and delivers one result.'),
    'workflow.auto_help': ('Oksoko, özet veya ekip çalışması gibi uygun bir akış seçer.', 'Oksoko chooses a workflow such as summarizing or working as a team.'),
    'workflow.council_help': ('İki farklı ajan görüş bildirir. Oksoko görüşleri tek yanıtta toplar.', 'Two agents give their perspectives. Oksoko combines them in one response.'),
    'workflow.court_help': ('Üç farklı ajan gerekir. Biri yanıtlar, biri eleştirir, üçüncüsü değerlendirir.', 'Three agents work independently. One answers, another critiques, and the third evaluates.'),
    'workflow.tournament_help': ('Üç farklı ajan gerekir. İkisi çözüm hazırlar, üçüncüsü aynı ölçütlerle karşılaştırır.', 'Two agents propose solutions and a third compares them against the same criteria.'),
    'workflow.shadow_help': ('Oksoko mevcut iş ve sohbet bağlamındaki riskleri inceler.', 'Oksoko reviews risks in the current work and chat context.'),
    'workflow.autopilot_help': ('Onayınızdan sonra bu iş planlanan saatte bir kez çalışır.', 'With your approval, this job runs once at the scheduled time.'),
    'status.awaiting_approval': ('Onay bekliyor', 'Awaiting approval'),
    'status.scheduled': ('Planlandı', 'Scheduled'),
    'status.queued': ('Sırada', 'Queued'),
    'status.running': ('Çalışıyor', 'Running'),
    'status.canceling': ('Durduruluyor', 'Stopping'),
    'status.succeeded': ('Tamamlandı', 'Completed'),
    'status.failed': ('Tamamlanamadı', 'Failed'),
    'status.paused_quota': ('Kota bekliyor', 'Waiting for quota'),
    'status.canceled': ('Durduruldu', 'Canceled'),
    'status.interrupted': ('Yarıda kaldı', 'Interrupted'),
    'status.pending': ('Bekliyor', 'Pending'),
    'status.leased': ('Hazırlanıyor', 'Preparing'),
    'status.needs_review': ('İnceleme gerekiyor', 'Needs review'),
    'status.blocked': ('Başlatılamadı', 'Blocked'),
    'status.starting': ('Başlıyor', 'Starting'),
    'status.unknown': ('Durum bilinmiyor', 'Unknown status'),
    'quota.available': ('Kullanılabilir', 'Available'),
    'quota.limited': ('Sınırlı', 'Limited'),
    'quota.exhausted': ('Kota doldu', 'Exhausted'),
    'quota.stale': ('Eski ölçüm', 'Out of date'),
    'quota.unknown': ('Kota bilgisi yok', 'Quota unknown'),
    'quota.auth_required': ('Oturum açılması gerekiyor', 'Sign-in required'),
    'quota.offline': ('Çevrimdışı', 'Offline'),
    'quota.gemini_models': ('Gemini modelleri', 'Gemini Models'),
    'quota.claude_gpt_models': ('Claude ve GPT modelleri', 'Claude and GPT models'),
    'approval.review_action': ('İşlemi kontrol edin', 'Review action'),
    'approval.confirm': ('Onaylayın', 'Approve'),
    'approval.review_schedule': ('Zamanlamayı inceleyin', 'Review schedule'),
    'approval.request_approval': ('Onaya götürün', 'Review before scheduling'),
    'approval.review_share': ('Gönderimi kontrol edin', 'Review message'),
    'approval.send_telegram': ('Telegram’a gönderin', 'Send to Telegram'),
    'approval.schedule_title': ('Zamanlamayı kontrol edin', 'Review the schedule'),
    'approval.schedule_scope': ('Bir kez · Salt okunur', 'Runs once · Read-only'),
    'approval.schedule_closed': ('Panel o saatte kapalıysa ilk açılışta çalışır.', 'If the panel is closed at the scheduled time, the job runs when it reopens.'),
    'approval.confirm_schedule': ('Zamanlamayı onaylayın', 'Approve schedule'),
    'error.target': ('İstek adresi panelle eşleşmiyor.', 'The request address does not match the panel.'),
    'error.unreachable': ('Sunucuya ulaşılamadı. Tekrar deneyin.', 'Could not reach the panel. Try again.'),
    'error.check_key': ('Erişim anahtarınızı kontrol edip tekrar deneyin.', 'Check your access key and try again.'),
    'error.access_required': ('Erişim anahtarı gerekli.', 'Enter the access key to unlock the panel.'),
    'error.action': ('İşlem tamamlanamadı. Tekrar deneyin.', 'The action could not be completed. Try again.'),
    'error.image_size': ('Görsel en fazla 2 MB olabilir.', 'Images must be 2 MB or smaller.'),
    'error.image_read': ('Görsel okunamadı.', 'Could not read the image.'),
    'error.file_size': ('20 KB’a kadar UTF-8 metin dosyası veya desteklenen bir görsel ekleyin.', 'Attach a UTF-8 text file up to 20 KB or a supported image.'),
    'error.file_encoding': ('Bu dosya UTF-8 metin olarak okunamadı.', 'Could not read this file as UTF-8 text.'),
    'error.missing_work': ('İşi kendi kelimelerinizle tarif edin.', 'Describe the job in your own words.'),
    'error.missing_time': ('Çalışma zamanı seçin.', 'Choose a run time.'),
    'error.key_in_work': ('Erişim anahtarını iş isteğinden çıkarın.', 'Remove the access key from the work request.'),
    'error.key_in_message': ('Erişim anahtarını mesajdan çıkarın.', 'Remove the access key from the message.'),
    'error.invalid_key': ('Geçerli bir erişim anahtarı girin.', 'Enter a valid access key.'),
    'error.invalid_language': ('Türkçe veya İngilizce seçin.', 'Choose Turkish or English.'),
    'error.invalid_mode': ('Basit veya Uzman görünümü seçin.', 'Choose Simple or Expert view.'),
    'error.invalid_preferences': ('Geçerli panel tercihleri girin.', 'Provide valid panel preferences.'),
    'error.queue_full': ('İş sırası dolu veya panel kapanıyor. Biraz sonra tekrar deneyin.', 'The panel queue is full or closing. Try again later.'),
    'error.project_removed': ('Proje artık kayıtlı değil.', 'Project is no longer registered.'),
    'error.deliverable_missing': ('Teslimat bulunamadı.', 'Deliverable not found.'),
    'error.deliverable_confirmation': ('Teslimatı açıkça onaylayın ve SHA-256 özetini gönderin.',
                                       'Explicitly confirm the delivery and supply its SHA-256 digest.'),
    'error.deliverable_unverified': ('Teslimat doğrulanamadı.', 'Deliverable could not be verified.'),
    'error.deliverable_not_discarded': (
        'Teslimat reddedilemedi. Uygulanmış, şu anda uygulanıyor veya incelemenizden sonra değişmiş olabilir. '
        'Sayfayı yenileyip yeniden inceleyin.',
        'The delivery could not be rejected. It may already be applied, be in the middle of an apply, or have '
        'changed since your review. Refresh the page and review it again.'),
    'error.project_busy': ('Projede çalışan bir iş var. Tamamlandığında tekrar deneyin.', 'A job is already running in this project. Try again when it finishes.'),
    'error.project_policy': ('Oksoko bu isteği engelledi. Proje ve ajan ayarlarını kontrol edin.', 'Oksoko blocked the request. Check the project and agent settings.'),
    'error.project_failed': ('Oksoko işi tamamlayamadı. Ayrıntılar için yerel Oksoko durumunu kontrol edin.', 'Oksoko could not complete the job. Check local Oksoko status for details.'),
    'error.project_provider_disabled': ('Seçilen ajan profili etkin değil.', 'The selected agent profile is not enabled.'),
    'error.project_provider_unavailable': ('Seçilen ajan profili kullanılamıyor. Ajanın kurulumunu ve oturumunu kontrol edin.', 'The selected agent profile is unavailable. Check its installation and sign-in.'),
    'error.project_provider_context': ('Oksoko, proje klasöründeki ajan ayarları nedeniyle işi başlatmadı.', 'Oksoko blocked the job because of agent settings in the project folder.'),
    'error.project_provider_settings_named': ('Ajanın yerel ayarlarındaki {settings} ayarı komut çalıştırmayı veya faturalandırmayı değiştirebilir. Oksoko güvenlik nedeniyle işi başlatmadı. Ayarlarınıza dokunmadan Oksoko için temiz bir ajan profili oluşturabilirsiniz.', 'The agent’s local settings include {settings}, which can change command execution or billing. Oksoko blocked the job for safety. Keep your settings and create a clean agent profile for Oksoko.'),
    'error.project_provider_settings': ('Ajanın yerel ayarlarında komut çalıştırmayı veya faturalandırmayı değiştirebilen bir ayar var. Oksoko güvenlik nedeniyle işi başlatmadı. Ayarlarınıza dokunmadan Oksoko için ayrı bir ajan profili ekleyebilirsiniz: oksoko agents profile-add (Kullanım kılavuzu, “Separate agent profiles”).', 'The agent’s local settings include an override that can change command execution or billing. Oksoko blocked the job for safety. Keep your settings and add a separate agent profile for Oksoko with oksoko agents profile-add (Usage guide, “Separate agent profiles”).'),
    'error.project_quota_denied': ('Kota sınırı veya kota rezervi nedeniyle iş başlatılamadı.', 'A quota limit or reserve prevented the job from starting.'),
    'error.member_failover_disabled': ('Bu adımı başka bir ajan devralabilir. Otomatik ajan geçişini etkinleştirin.', 'Another agent could take this stage. Enable automatic failover.'),
    'error.member_policy_refusal': ('Sağlayıcı, güvenlik politikası gereği bu adımı durdurdu.', 'The provider stopped this stage under its safety policy.'),
    'error.quota_after_result': ('Ajanın kotası sonuç ürettikten sonra doldu. Görevi yeniden çalıştırmadan önce inceleyin.', 'The agent ran out of quota after producing a result. Review the task before running it again.'),
    'error.admission_no_agent': ('Uygun ajan yok.', 'No eligible agent.'),
    'error.admission_worker': ('Alt işin incelenmesi gerekiyor', 'Worker subtask requires attention'),
    'error.no_output': ('Ajan kullanılabilir bir yanıt vermeden bitirdi.', 'The agent finished without returning a usable answer.'),
    'error.no_changes': ('Ajan hiçbir dosyayı değiştirmeden bitirdi.', 'The agent finished without changing any file.'),
    'error.unfinished_delivery': ('Ajanın süresi doldu. Yarım kalan değişiklikleri incelemeniz için kaydedildi.', 'The agent ran out of time. Its unfinished changes were captured for review.'),
    'error.changes_not_captured': ('Ajanın süresi doldu ve değişiklikleri kaydedilemedi. Ajanın çalışma kopyasını inceleyin.', 'The agent ran out of time and its changes could not be captured. Review its retained checkout.'),
    'error.write_changes_unverified': ('Oksoko proje dosyalarındaki değişiklikleri doğrulayamadı.', 'Oksoko could not verify project file changes.'),
    'error.admission_lease': ('İş başlatılmadan önce kilit yenilemesi zaman aşımına uğradı.', 'Timed out renewing the launch lease'),
    'error.admission_plugin': ('Kayıtlı süreç eklentileri doğrudan seçilmelidir.', 'Registered process plugins require explicit selection'),
    'error.agy_readonly': (
        'Antigravity salt okunur işleri yalnızca işletim sisteminin salt okunur korumalı alanında '
        '(os_readonly_sandbox, Linux) alır, çünkü plan kipi yazmayı güvenilir biçimde engellemez. '
        'Başka bir ajan seçin.',
        'Antigravity takes read-only work only inside the read-only system sandbox (os_readonly_sandbox, Linux), '
        'because its plan mode does not reliably stop writes. Choose another agent.',
    ),
    'error.agy_shared': (
        'Antigravity bu sürümde bu ortak işe katılamaz. '
        'Claude Code veya Codex gibi başka bir ajanla yeni bir iş başlatın.',
        'Antigravity cannot take part in this shared job in this version. '
        'Start a new job with another agent, such as Claude Code or Codex.',
    ),
    'error.admission_sandbox': ('Salt okunur işletim sistemi yalıtımı ayrı bir süreçte çalışan ajan gerektirir.', 'OS read-only sandbox requires an out-of-process adapter'),
    'error.admission_sandbox_changed': ('Salt okunur yalıtım politikası iş başlatılmadan önce değişti.', 'The read-only sandbox policy changed before launch'),
    'error.admission_unauthorized': ('Ajanın bu işi başlatma yetkisi artık yok.', 'Provider is no longer authorized for dispatch'),
    'agent.grok_chat_only': ('Grok Build, yalnızca sohbet modunda genel kuralları yükleyebilir. Yalnızca sohbet işleri için başka bir ajan seçin.', 'Grok Build can load global rules in chat-only mode. Choose another agent for chat-only work.'),
    'error.admission_isolation_required': ('Bu ajanı başlatmak için yalıtım gerekiyor.', 'Isolation is required to launch this agent.'),
    'error.admission_provider_context_invalid': ('Ajanın yerel çalışma bağlamı doğrulanamadı.', 'The agent’s local execution context could not be verified.'),
    'error.admission_provider_context_changed': ('Ajanın yerel çalışma bağlamı değişti. Yeniden doğrulayın.', 'The agent’s local execution context changed. Verify it again.'),
    'error.admission_settings_named': ('Yerel ajan ayarları çakışıyor: {settings}. Oksoko için ayrı bir profil oluşturun.', 'Local agent settings conflict: {settings}. Create a separate profile for Oksoko.'),
    'error.admission_settings_override': ('Yerel ajan ayarları çakışıyor. Oksoko için ayrı bir profil oluşturun.', 'Local agent settings conflict. Create a separate profile for Oksoko.'),
    'error.admission_metadata_probe_failed': ('Ajan bilgileri doğrulanamadı. Yeniden doğrulayın.', 'Agent information could not be confirmed. Verify it again.'),
    'error.admission_billing_denied': ('Faturalandırma ayarları doğrulanamadı. Ajan hesabını kontrol edin.', 'Billing settings could not be confirmed. Check the agent account.'),
    'error.admission_model_unverified': ('Seçilen model doğrulanamadı.', 'The selected model could not be verified.'),
    'error.unsupported_effort_supported': (
        '{adapter} adaptörü bu model için istenen akıl yürütme düzeyini desteklemiyor (desteklenen düzeyler: {efforts})',
        'Adapter {adapter} does not support the requested effort for this model (supported efforts: {efforts})',
    ),
    'error.unsupported_effort_none': (
        '{adapter} adaptörü bu model için istenen akıl yürütme düzeyini desteklemiyor (bu model akıl yürütme düzeyini desteklemiyor)',
        'Adapter {adapter} does not support the requested effort for this model (this model supports no effort levels)',
    ),
    'error.idempotency_policy_fields': (
        'Tekrar anahtarı farklı bir görev politikasına bağlı (farklı alanlar: {fields})',
        'Idempotency key is already bound to a different task policy (differing fields: {fields})',
    ),
    'error.idempotency_worker_fields': (
        'Tekrar anahtarı farklı bir çalışan isteğine bağlı (farklı alanlar: {fields})',
        'Idempotency key is already bound to a different worker request (differing fields: {fields})',
    ),
    'error.idempotency_plan_fields': (
        'Tekrar anahtarı farklı bir yürütme planına bağlı (farklı alanlar: {fields})',
        'Idempotency key is already bound to a different execution plan (differing fields: {fields})',
    ),
    'admission.quota_reserve': ('{provider} için kalan kota kritik işler için ayrıldı (--priority critical kullanın).', 'Provider {provider} blocked by Quota Reserve (use --priority critical)'),
    'admission.quota_unknown': ('{provider} için %{threshold} sert kota eşiği güncel kota bilgisi gerektiriyor.', 'Provider {provider} unavailable: Hard quota threshold ({threshold}%) requires fresh quota telemetry'),
    'admission.quota_threshold': ('{provider} için kullanılabilir kota %{usable}, sert kota eşiği %{threshold}.', 'Provider {provider} unavailable: Usable capacity {usable}% is below hard quota threshold {threshold}%'),
    'guardian.finding.blocked': ('İş engellendi.', 'The job is blocked.'),
    'error.project_paid_session': ('Ajan ücretli kullanım bildirdi. Aboneliğe bağlı profili seçip tekrar deneyin.', 'The agent reported paid usage. Select your subscription profile and try again.'),
    'error.project_billing_unverified': ('Ajanın aboneliği doğrulanamadı. Resmî uygulamadaki oturumu kontrol edin.', 'The agent’s subscription could not be verified. Check sign-in in its official app.'),
    'error.project_no_eligible_provider': ('Ajan uygunluk denetimi nedeniyle iş başlatılamadı. Ajan ve proje yönlendirme ayarlarını kontrol edin.', 'No eligible agent could start the job. Check agent and project routing settings.'),
    'error.project_worker_accounts_excluded': ('Dosya değişikliği yapacak ajanın otomatik seçilmesi gerekir. Hesap yönlendirme ayarları bu projede izin verilen tüm profilleri otomatik seçimin dışında bırakıyor. Yönetici seçimi yalnızca koordinatörü belirler.', 'Write jobs require an automatically selected worker. Account routing settings exclude every profile allowed for this project from automatic selection. The director selection applies only to the coordinator.'),
    'error.quota_busy': ('Kotalar zaten güncelleniyor.', 'Quota refresh is already running.'),
    'error.opencode_model': ('Listelenen ücretsiz bir OpenCode modeli seçin veya otomatik seçime dönün.',
                             'Choose a listed free OpenCode model or reset to automatic selection.'),
    'error.rejected': ('İstek reddedildi.', 'Request rejected.'),
    'error.connector_hosts': ('Yalnızca genel HTTPS ana makinelerine izin verilir (en fazla 16).',
                              'Enter up to 16 public HTTPS hosts.'),
    'error.connector_request': ('Bağlayıcı isteği başarısız oldu. İzni, parametreleri ve onayı kontrol edin.',
                                'Connector request failed. Check the grant, parameters, and approval.'),
    'error.media_extract': ('Bu dosya işlenemedi. Projeye göre yolu, dosya türünü ve boyut sınırını kontrol edin.',
                            'Could not extract this file. Check the project-relative path, file type, and size limit.'),
    'error.media_tool': ('Bu işlem için gereken medya aracı bulunamadı.',
                         'The media tool required for this action is unavailable.'),
    'error.media_timeout': ('Medya işleme zaman sınırını aştı.', 'Media extraction exceeded its time limit.'),
    'error.origin': ('İstek panelin adresiyle eşleşmedi. Sayfayı yenileyip tekrar deneyin.', 'The request origin did not match the panel.'),
    'error.invalid_project': ('Proje kimliği geçersiz.', 'Invalid project ID.'),
    'error.content_type': ('application/json bekleniyor.', 'Expected application/json.'),
    'error.length': ('İstek uzunluğu geçersiz.', 'Invalid request length.'),
    'error.body_size': ('İstek gövdesi çok büyük.', 'Request body is too large.'),
    'error.json': ('JSON gövdesi geçersiz.', 'Invalid JSON body.'),
    'error.object': ('JSON nesnesi bekleniyor.', 'Expected a JSON object.'),
    'error.submission': ('Proje kimliğini, isteği ve isterseniz başlangıç ajanını belirtin.', 'Provide a project ID, prompt and optional starting provider.'),
    'error.prompt_length': ('Kontrol karakteri içermeyen 1–{limit} karakterlik bir istek girin.', 'Enter a prompt of 1 to {limit} characters without control characters.'),
    'error.key_in_prompt': ('Erişim anahtarını istekten çıkarın.', 'Remove the panel access key from the prompt.'),
    'error.provider_not_allowed': ('Seçilen ajan bu proje için izinli değil.', 'The selected provider is outside the project allowlist.'),
    'error.workspace_read': ('Çalışma alanı seçimi sohbet geçmişi okunurken kullanılabilir.', 'Workspace selection is available for chat history reads.'),
    'error.workspace_selection': ('Çalışma alanı seçimi geçersiz.', 'Invalid workspace selection.'),
    'error.workspace_one': ('Bir çalışma alanı kimliği belirtin.', 'Provide one workspace ID.'),
    'error.workspace_optional': ('Yalnızca isteğe bağlı çalışma alanı ve sohbet kimliği belirtilebilir.', 'Provide only an optional workspace ID and chat ID.'),
    'error.chat_missing': ('Sohbet bulunamadı.', 'Conversation not found.'),
    'error.message_request': ('Mesaj metni veya istek kimliği geçersiz.', 'Invalid message text or request ID.'),
    'error.method': ('Bu işlem burada kullanılamıyor.', 'This action is unavailable here.'),
    'error.work_history': ('Yerel iş geçmişine ulaşılamadı.', 'Could not access local work history.'),
    'error.folder_address': ('Klasör adresi geçersiz.', 'Invalid folder address.'),
    'error.job_missing': ('İş bulunamadı.', 'Job not found.'),
    'error.job_action': ('İş işlemi geçersiz.', 'Invalid job action.'),
    'error.quota_project': ('Kota güncellemesi için isterseniz bir proje kimliği belirtin.', 'Provide an optional project ID for quota refresh.'),
    'error.page_missing': ('Sayfa bulunamadı.', 'Page not found.'),
    'error.local_state': ('Yerel Oksoko verileri okunamadı veya güncellenemedi.', 'Could not read or update local Oksoko state.'),
    'error.chat_busy': ('Sohbet şu anda meşgul. Biraz sonra tekrar deneyin.', 'Chat is busy. Try again in a moment.'),
    'error.chat_directory_changed': ('Projenin klasörü değişti. Projeyi kontrol edip mesajı yeniden gönderin.', 'The project directory changed. Check the project, then send the message again.'),
    'error.chat_duplicate': ('Bu mesaj daha önce gönderildi. Son yanıtı görmek için sohbeti yeniden açın.', 'This chat request was already submitted.'),
    'error.chat_history': ('Sohbet geçmişine ulaşılamadı.', 'Could not access local conversation history.'),
    'error.chat_no_service': ('Sohbet için kullanılabilir bir hizmet bulunamadı.', 'Chat needs an eligible provider. Ask the operator to check provider setup, login, and billing.'),
    'error.chat_login': ('Sohbet hizmetinde oturum açılması gerekiyor.', 'The chat provider needs a login. Ask the operator to sign in.'),
    'error.chat_capacity': ('Sohbet hizmeti kapasitesine ulaştı. Daha sonra tekrar deneyin.', 'The chat provider is out of capacity. Try again later.'),
    'error.chat_failed': ('Sohbet hizmeti yanıt veremedi. Tekrar deneyin.', 'The chat provider could not complete the request. Try again.'),
    'error.chat_empty': ('Sohbet hizmeti boş yanıt verdi. Tekrar deneyin.', 'The chat provider returned an empty reply. Try again.'),
    'error.chat_invalid_reply': ('Sohbet hizmeti geçerli bir yanıt veremedi. Tekrar deneyin.', 'The chat provider returned an invalid reply. Try again.'),
    'chat.project_snapshot_unavailable': ('Proje dosyalarının kopyası hazırlanamadı. Bu yanıt proje dosyaları okunmadan verildi.', 'The project copy was unavailable. This reply was generated without project files.'),
    'error.chat_run': ('Mesaj işlenemedi. Tekrar deneyin.', 'Could not run the chat request. Try again.'),
    'error.message_long': ('Mesaj çok uzun. Kısaltıp tekrar deneyin.', 'The message is too long.'),
    'error.message_invalid': ('Geçerli bir mesaj girin.', 'Enter a valid message.'),
    'error.message_utf8': ('Mesaj geçerli UTF-8 olmalı.', 'The message must be valid UTF-8.'),
    'error.request_id_invalid': ('Geçerli bir istek kimliği girin.', 'Enter a valid request ID.'),
    'error.request_id_long': ('İstek kimliği çok uzun.', 'The request ID is too long.'),
    'error.request_id_utf8': ('İstek kimliği geçerli UTF-8 olmalı.', 'The request ID must be valid UTF-8.'),
    'error.chat_id': ('Sohbet kimliği geçersiz.', 'Invalid conversation ID.'),
    'error.workspace_id': ('Çalışma alanı kimliği geçersiz.', 'Invalid workspace ID.'),
    'error.workspace_missing': ('Çalışma alanı kayıtlı değil.', 'Workspace is not registered.'),
    'error.chat_active_work': ('Sohbette bekleyen veya çalışan bir iş var. İşi iptal edin ya da bitmesini bekleyin, sonra yeniden deneyin.', 'Conversation has pending or active work. Cancel the job or let it finish, then try again.'),
    'error.attachment': ('Geçerli bir dosya ekleyin.', 'Attach a valid file.'),
    'error.file_name': ('Dosya adı geçersiz.', 'Invalid file name.'),
    'error.image_data': ('Görsel verisi geçersiz.', 'Invalid image data.'),
    'error.image_format': ('PNG, JPEG veya WebP biçiminde bir görsel ekleyin.', 'Attach a PNG, JPEG, or WebP image.'),
    'error.attachment_format': ('Desteklenen bir metin dosyası veya görsel ekleyin.', 'Attach a supported text file or image.'),
    'error.project_auth_changed': ('Bu iş için proje yetkisi değişti.', 'Project authorization changed for this workflow.'),
    'error.outside_root': ('Kayıtlı proje, iş klasörleri için ayarlanan dizinin dışında.', 'Registered project is outside the configured workflow folder root.'),
    'error.scoped_work': ('Bu iş için bağlı bir proje ve yeni sohbet gerekiyor.', 'Scoped workflows require a bound project and a new conversation.'),
    'error.work_request': ('İş isteği geçersiz.', 'Invalid work request.'),
    'error.work_chat_folder': ('Sohbetin projesinden bir klasör seçin veya klasör seçimini kaldırın.', 'Choose a folder in the chat project or clear the folder selection.'),
    'error.workflow': ('Geçerli bir çalışma biçimi seçin.', 'Choose a valid workflow.'),
    'error.autopilot_time': ('Autopilot için bir zaman seçin.', 'Choose a time for Autopilot.'),
    'error.invalid_time': ('Çalıştırma zamanı geçersiz.', 'Invalid run time.'),
    'error.schedule_mode': ('Zamanlama yalnızca Autopilot için kullanılabilir.', 'Scheduling is only available for Autopilot.'),
    'error.work_duplicate': ('Bu iş isteği daha önce başka bilgilerle gönderildi.', 'This work request was already submitted with different details.'),
    'error.work_request_unconfirmed': ('Bu iş isteği daha önce ulaşmış olabilir, ancak şu anda doğrulanamıyor. İş listesine bakın ya da klasörünü ve projesini denetleyip yeniden gönderin.', 'This work request may have arrived earlier, but it cannot be checked now. Look for it in the job list, or check its folder and project and send it again.'),
    'error.files_required': ('Bu iş dosya incelemesi istiyor. Proje veya klasör seçin ya da dosyayı ekleyin.', 'This job requires file inspection. Select a project or folder, or attach the file.'),
    'error.agent_count': ('Bu çalışma biçimi için {count} farklı ajan gerekiyor. Tek ajanla Analiz ekibi seçeneğini kullanabilirsiniz.', 'This workflow needs {count} different agents. You can use Analysis team with one agent.'),
    'error.time_range': ('Önümüzdeki 30 gün içinde bir zaman seçin.', 'Choose a time within the next 30 days.'),
    'error.work_queue': ('İş sırası dolu. Bir iş tamamlandığında tekrar deneyin.', 'The queue is full. Try again when a job finishes.'),
    'error.schedule_approval': ('Bu zamanlama onayı geçersiz veya daha önce kullanıldı.', 'This schedule approval is invalid or has already been used.'),
    'error.schedule_expired': ('Seçilen zaman geçti. Yeni bir iş planlayın.', 'The scheduled time has passed. Schedule a new job.'),
    'error.resume_state': ('Yalnızca kota bekleyen iş sürdürülebilir.', 'Only jobs waiting for quota can resume.'),
    'error.review_value': ('Geçerli bir değerlendirme seçin.', 'Choose a valid review.'),
    'error.review_state': ('Bu sonuç için değerlendirme kaydedilemiyor.', 'A review cannot be saved for this result.'),
    'error.telegram_setup': ('Telegram paylaşımı için bu Oksoko kurulumunda bot ayarlanmalı.', 'Configure a Telegram bot in this Oksoko installation to share jobs.'),
    'error.share_state': ('Yalnızca tamamlanmış bir iş paylaşılabilir.', 'Only completed jobs can be shared.'),
    'error.share_started': ('Bu paylaşım daha önce başlatıldı.', 'Sharing has already started.'),
    'error.share_changed': ('Paylaşım önizlemesi değişti. Yeniden kontrol edin.', 'The share preview changed. Review it again.'),
    'error.share_unknown': ('Telegram gönderiminin sonucu doğrulanamadı. Tekrar gönderilmedi.', 'Telegram delivery could not be verified. The message was not sent again.'),
    'error.folder_root': ('Klasör proje dizinine ait olmalı.', 'Select a folder inside the project directory.'),
    'error.folder_unavailable': ('Klasör bulunamadı veya açılamadı.', 'The folder could not be found or opened.'),
    'error.folder_missing': ('Bir proje klasörü seçin.', 'Select a project folder.'),
    'error.folder_private': ('Oksoko veri klasörü iş bağlamı olarak kullanılamaz.', 'The Oksoko data directory cannot be used as job context.'),
    'error.folder_changed': ('İşin seçildiği klasör değişti. Yeni bir iş başlatın.', 'The selected folder has changed. Start a new job.'),
    'error.folder_project_boundary': ('Uygulanan proje kurallarına uygun bir klasör seçin.', 'Select a folder covered by the project policy for this job.'),
    'error.folder_moved_project': (
        'Bir alt klasör, taşınmış veya silinmiş kayıtlı bir projeden ayırt edilemiyor. '
        'O projeyi `oksoko rebind` ile yenileyin veya `oksoko forget` ile kaldırın, sonra yeni bir iş başlatın.',
        'A subfolder cannot be told apart from a registered project that was moved or deleted. '
        'Renew that project with `oksoko rebind` or remove it with `oksoko forget`, then start a new job.',
    ),
    'error.folder_context_changed': ('Klasör kopyasının sınırları doğrulanamadı. Yeni bir iş başlatın.', 'The folder snapshot boundaries could not be verified. Start a new job.'),
    'error.folder_size': ('Klasör çok büyük. Daha dar bir alt klasör seçin.', 'The folder is too large. Select a smaller subfolder.'),
    'error.folder_depth': ('Klasör ağacı çok derin. Daha dar bir alt klasör seçin.', 'The folder tree is too deep. Select a smaller subfolder.'),
    'error.folder_empty': ('Klasörde okunabilecek proje veya belge dosyası bulunamadı.', 'No readable project files or documents were found in this folder.'),
    'error.work_failed': ('İş tamamlanamadı. Yeniden deneyebilirsiniz.', 'The job failed. You can try again.'),
    'error.agy_workspace': ('Antigravity için geçici çalışma alanı oluşturulamadı.', 'Could not create a temporary workspace for Antigravity.'),
    'error.agy_git': ('Antigravity için bu makinede Git gerekli.', 'Antigravity requires Git on this device.'),
    'error.independent_quota': ('Bu çalışma biçimi için kotası uygun {count} ayrı ajan gerekiyor.', 'This workflow needs {count} independent agents with available quota.'),
    'error.work_agent': ('Bu iş için kullanılabilir bir ajan ayarlanmalı.', 'Configure an available agent for this job.'),
    'error.agent_permission': ('Bu rol için seçilen ajanın proje izni değişti.', 'Project access changed for the agent selected for this role.'),
    'error.agent_quota': ('Uygun ajan kotası dolu.', 'Eligible agents are out of quota.'),
    'error.human_review': ('Bu adımın sonucu insan incelemesi gerektiriyor.', 'This step requires human review.'),
    'error.confirm_copy_deletion': ('İşi iptal etmek için özel kopyanın silinmesini onaylayın.',
                                    'Confirm deletion of the private copy to cancel this job.'),
    'error.recovery_running': ('Core bu adımı hâlâ çalıştırıyor. Sonuç yeniden kontrol edilecek.',
                               'Core is still running this step. The result will be checked again.'),
    'error.recovery_canceling': ('Core bu adımı hâlâ çalıştırıyor. İptal doğrulanmalı.',
                                 'Core is still running this step. Cancellation needs verification.'),
    'error.step_timeout': ('Ajan bu adımı {seconds} saniye içinde tamamlayamadı.', 'The agent could not complete this step within {seconds} seconds.'),
    'error.step_agent': ('Bu adımı çalıştırmak için uygun ve oturumu açık bir ajan gerekiyor.', 'This step requires an eligible, signed-in agent.'),
    'error.step_failed': ('Ajan bu adımı tamamlayamadı.', 'The agent could not complete this step.'),
    'error.step_result': ('Ajan geçerli bir sonuç döndürmedi.', 'The agent did not return a valid result.'),
    'error.image_agent': ('Bu görseli incelemek için görsel destekli bir ajan ayarlanmalı.', 'Configure an agent that supports images to inspect this image.'),
    'phase.image': ('Görseli inceleyin', 'Inspect image'),
    'phase.plan': ('İşi planlayın', 'Plan the job'),
    'phase.team': ('Alt görevleri yürüt ve birleştir', 'Run and combine subtasks'),
    'phase.author': ('Bir çözüm hazırlayın', 'Draft a solution'),
    'phase.critic': ('Çözümü eleştir', 'Critique the solution'),
    'phase.candidate-a': ('İlk çözümü hazırlayın', 'Draft the first solution'),
    'phase.candidate-b': ('İkinci çözümü hazırlayın', 'Draft the second solution'),
    'phase.candidate-c': ('Üçüncü çözümü hazırlayın', 'Draft the third solution'),
    'phase.candidate-d': ('Dördüncü çözümü hazırlayın', 'Draft the fourth solution'),
    'phase.judge-a': ('İlk çözümü değerlendir', 'Review the first solution'),
    'phase.judge-b': ('İkinci çözümü değerlendir', 'Review the second solution'),
    'phase.judge-c': ('Üçüncü çözümü değerlendir', 'Review the third solution'),
    'phase.judge-d': ('Dördüncü çözümü değerlendir', 'Review the fourth solution'),
    'phase.verify': ('Sonucu değerlendir', 'Review the result'),
    'phase.verify-worker-1': ('İlk alt görevi değerlendir', 'Review the first subtask'),
    'phase.verify-worker-2': ('İkinci alt görevi değerlendir', 'Review the second subtask'),
    'phase.verify-worker-3': ('Üçüncü alt görevi değerlendir', 'Review the third subtask'),
    'phase.verify-worker-4': ('Dördüncü alt görevi değerlendir', 'Review the fourth subtask'),
    'phase.verify-worker-5': ('Beşinci alt görevi değerlendir', 'Review the fifth subtask'),
    'phase.verify-worker-6': ('Altıncı alt görevi değerlendir', 'Review the sixth subtask'),
    'phase.watch': ('Riskleri inceleyin', 'Review risks'),
    'phase.child': ('Alt görev {count}', 'Subtask {count}'),
    'verification.scope': ('İstenen kapsam', 'Requested scope'),
    'verification.grounding': ('Dayanak', 'Grounding'),
    'verification.uncertainty': ('Belirsizlik', 'Uncertainty'),
    'verification.received': ('Yanıt alındı', 'Answer received'),
    'verification.unverified': ('Değerlendirme doğrulanamadı', 'Review could not be verified'),
    'verification.evidence': ('Değerlendirmenin dayanağı doğrulanamadı', 'Review evidence could not be verified'),
    'verification.reason': ('Değerlendirmenin gerekçesi eksik', 'Review rationale is missing'),
    'verification.independent': ('Bağımsız değerlendirme için ayrı bir uygun ajan gerekiyor', 'Independent review requires another eligible agent'),
    'verification.incomplete': ('Bağımsız değerlendirme tamamlanamadı', 'Independent review could not be completed'),
    'verification.subtask': ('Alt görev {count} değerlendirmesi', 'Subtask {count} review'),
    'review.not_requested': ('İstenmedi', 'Not requested'),
    'review.optional_missing': ('İsteğe bağlı değerlendirme eksik', 'Optional review missing'),
    'review.required_missing': ('Zorunlu değerlendirme eksik', 'Required review missing'),
    'review.passed': ('Geçti', 'Passed'),
    'review.failed': ('Başarısız', 'Failed'),
    'review.reason.no_other_eligible_profile': ('Bağımsız değerlendirme için başka bir uygun profil yok.', 'No other eligible profile is available for independent review.'),
    'review.reason.profile_unavailable': ('Bağımsız değerlendirme için izinli olan başka profil başlatılamadı. `oksoko doctor` ile denetleyin.', 'Another profile is allowed for the independent review, but it could not be started. Check it with `oksoko doctor`.'),
    'review.reason.no_verified_sign_in': ('Bağımsız değerlendirici için doğrulanmış bir oturum bulunamadı.', 'No verified sign-in is available for an independent reviewer.'),
    'review.reason.probe_unclear': ('Bağımsız değerlendiricinin oturum durumu denetlenemedi.', 'The independent reviewer sign-in status could not be checked.'),
    'review.reason.quota': ('Bağımsız değerlendiricinin kullanılabilir kotası yok.', 'No independent reviewer has available quota.'),
    'review.reason.timeout': ('Bağımsız değerlendirme zaman aşımına uğradı.', 'Independent review timed out.'),
    'review.reason.review_unverified': ('Bağımsız değerlendirme çıktısı doğrulanamadı.', 'Independent review output could not be verified.'),
    'review.reason.error': ('Bağımsız değerlendirme tamamlanamadı.', 'Independent review could not be completed.'),
    'review.notice_optional': ('Yanıt tamamlandı, ancak {count} isteğe bağlı bağımsız değerlendirme eksik: {reasons}', 'Answer completed, but {count} optional independent review(s) are missing: {reasons}'),
    'review.notice_required': ('{count} zorunlu bağımsız değerlendirme tamamlanamadı: {reasons}', '{count} required independent review(s) could not be completed: {reasons}'),
    'wait.another_job_running': ('Öncesinde başka bir iş çalışıyor.', 'Waiting behind another running job.'),
    'wait.another_job_running_pos': ('Öncesinde başka bir iş çalışıyor (sıra konumu: {position}).', 'Waiting behind another running job (queue position {position}).'),
    'wait.queued_behind_others': ('Sırada bekleyen {ahead} işin ardından çalışacak (sıra konumu: {position}).', 'Queued behind {ahead} earlier job(s) (queue position {position}).'),
    'wait.no_runner_active': ('Etkin bir iş yürütücüsü yok (sıra konumu: {position}). Web panelini veya `oksoko work serve` komutunu başlatın.', 'No workflow runner is active (queue position {position}). Start the web panel or run `oksoko work serve`.'),
    'wait.quota': ('Uygun ajan kotası bekleniyor (sıfırlanma zamanı bilinmiyor).', 'Waiting for eligible agent quota (reset time unknown).'),
    'wait.quota_reset': ('Uygun ajan kotası bekleniyor (sıfırlanma: {reset_at}).', 'Waiting for eligible agent quota (resets at {reset_at}).'),
    'wait.project_lock': ('Proje kilidi nedeniyle bekliyor (sıra konumu: {position}).', 'Waiting for project lock to clear (queue position {position}).'),
    'wait.scheduled': ('Zamanlanan çalıştırma saati bekleniyor ({run_at}).', 'Waiting for scheduled time ({run_at}).'),
    'wait.awaiting_approval': ('Çalıştırma zamanı için açık onay bekleniyor ({run_at}).', 'Waiting for explicit schedule approval ({run_at}).'),
    'wait.ready': ('Sırada sonraki iş olarak çalışmaya hazır.', 'Ready to run next in queue.'),
    'recovery.interrupted_step': ('{step} adımı kesildi (yazma yok, yeniden başlatma yeni ajan çağrısı kullanabilir; tamamlanan adımlar: {completed}). Önizleme için: {command}', 'Step `{step}` was interrupted (no file writes, resuming may use a new provider call; completed steps: {completed}). Preview next step: {command}'),
    'recovery.cannot_resume_write': ('Dosya yazabilen adımlar bu yolla sürdürülemez.', 'Steps that could write files cannot be resumed this way.'),
    'recovery.cannot_resume_cut': ('Kesilmiş veya doğrulanmamış yanıt üreten bir adım sürdürülemez.', 'A step that produced a cut or unverified answer cannot be resumed this way.'),
    'recovery.cannot_resume_copy_changed': ('Seçilen klasör veya kaydedilmiş kopyası değiştiği için iş sürdürülemez.', 'The selected folder or its saved copy changed, so this job cannot be resumed.'),
    'recovery.cannot_resume_running': ('Önceki denemenin sona erdiği doğrulanamadı.', 'The previous attempt is not proven to have ended.'),
    'recovery.cannot_resume_context': ('İşin bağlamı veya adım kaydı doğrulanamadı.', 'The job context or stage record could not be verified.'),
    'recovery.cannot_resume_other': ('Bu iş doğrudan sürdürülemez; inceleyip gerekirse iptal edin.', 'This job cannot be resumed directly; review and cancel it if needed.'),
    'recovery.confirm_resume': ('Kesilen adımı sürdür', 'Resume interrupted step'),
    'onboarding.title': ('Kurulum', 'Setup'),
    'onboarding.help': ('Ajanlarınızı seçin, aboneliklerini doğrulayın, ardından planı hazırlayıp onaylayın.', 'Choose your agents, verify their subscriptions, then prepare and approve the plan.'),
    'onboarding.check': ('Kurulumu denetleyin', 'Check setup'),
    'onboarding.checking': ('Kurulum denetleniyor…', 'Checking setup…'),
    'onboarding.tools': ('Bu bilgisayardaki araçlar', 'Tools on this computer'),
    'onboarding.found': ('bulundu', 'found'),
    'onboarding.missing': ('bulunamadı', 'missing'),
    'onboarding.providers': ('Kullanılacak ajanlar', 'Agents to use'),
    'onboarding.credentials': ('Oksoko parola, API anahtarı veya oturum belirteci istemez. Her ajana kendi resmi uygulamasında giriş yapın.', 'Oksoko never asks for passwords, API keys, or sign-in tokens. Sign in to each agent in its own official app.'),
    'onboarding.signin_claude': ('Terminalde claude komutunu çalıştırın ve /login ile giriş yapın.', 'Run claude in a terminal and sign in with /login.'),
    'onboarding.signin_codex': ('Terminalde codex login komutunu çalıştırın.', 'Run codex login in a terminal.'),
    'onboarding.signin_gemini': ('Terminalde gemini komutunu çalıştırın ve Google ile giriş yapın.', 'Run gemini in a terminal and sign in with Google.'),
    'onboarding.signin_agy': ('Antigravity uygulamasını açın ve hesabınızla giriş yapın.', 'Open the Antigravity app and sign in with your account.'),
    'onboarding.signin_grok': ('Terminalde grok login --device-auth komutunu çalıştırın.', 'Run grok login --device-auth in a terminal.'),
    'onboarding.signin_kimi': ('Terminalde kimi login --region global komutunu çalıştırın.', 'Run kimi login --region global in a terminal.'),
    'onboarding.signin_other': ('Bu ajanın kendi belgelerindeki resmi giriş adımlarını izleyin.', 'Follow the official sign-in steps in this agent’s own documentation.'),
    'onboarding.verify': ('Seçili profilleri doğrulayın', 'Verify selected profiles'),
    'onboarding.verifying': ('Seçili ajanların oturum ve ücret bilgileri denetleniyor…', 'Checking sign-in and billing for the selected agents…'),
    'onboarding.verified': ('Seçili ajanlar doğrulandı. Planı hazırlayabilirsiniz.', 'Selected agents verified. You can prepare the plan.'),
    'onboarding.verification_blocked': ('İşaretli sorunları çözün ve yeniden doğrulayın.', 'Resolve the marked issues and verify again.'),
    'onboarding.verification_timeout': ('Doğrulama zaman aşımına uğradı. Biraz sonra tekrar deneyin.', 'Verification timed out. Try again in a moment.'),
    'onboarding.verification_detail': ('Aşama {stage} · {milliseconds} ms', 'Stage {stage} · {milliseconds} ms'),
    'onboarding.stage.waiting': ('Sıra bekleme', 'Waiting'),
    'onboarding.stage.validation': ('İstek denetimi', 'Request validation'),
    'onboarding.stage.discovery': ('Oturum ve ücret bilgisi kontrolü', 'Sign-in and billing discovery'),
    'onboarding.stage.admission': ('Kullanım uygunluğu denetimi', 'Eligibility check'),
    'onboarding.admitted': ('Doğrulandı', 'Verified'),
    'onboarding.reason.unknown_profile': ('Bu ajan tanımlı değil', 'This agent is not registered'),
    'onboarding.reason.disabled': ('Bu ajan kapalı', 'This agent is turned off'),
    'onboarding.reason.discovery_only': ('Bu ajan yalnızca keşif için kullanılabilir', 'This agent is available for discovery only'),
    'onboarding.reason.paid_session': ('Ücretli API oturumu bildirildi', 'A paid API session was reported'),
    'onboarding.reason.settings_override': ('Ajanın mevcut ayarları Oksoko ile kullanımı engelliyor. Ayarlarınıza dokunmadan ayrı bir ajan profili ekleyebilirsiniz: oksoko agents profile-add (Kullanım kılavuzu, “Separate agent profiles”).', 'The agent’s current settings prevent managed use. Keep them and add a separate agent profile with oksoko agents profile-add (Usage guide, “Separate agent profiles”).'),
    'onboarding.reason.billing_unverified': ('Abonelik doğrulanamadı', 'Subscription could not be verified'),
    'onboarding.reason.verification_stale': ('Doğrulama güncel değil. Ajanı yeniden doğrulayın.', 'Verification is out of date. Verify the agent again.'),
    'onboarding.reason.verification_failed': ('Oturum ve ücret bilgileri denetlenemedi', 'Sign-in and billing could not be checked'),
    'onboarding.reason.verification_timeout': ('Doğrulama zaman aşımına uğradı', 'Verification timed out'),
    'onboarding.reason.provider_unavailable': ('Ajanın uygulaması kullanılamıyor', 'The agent’s app is unavailable'),
    'onboarding.reason.sign_in_required': ('Ajanın uygulamasında giriş yapın', 'Sign in to the agent’s app'),
    'onboarding.reason.routing_policy': ('Seçilen yönlendirme kuralı bu ajana izin vermiyor', 'The selected routing policy does not allow this agent'),
    'onboarding.reason.protected_source': ('Çalışan Oksoko kaynağı korunuyor', 'The running Oksoko source is protected'),
    'onboarding.routing_policy': ('Yönlendirme kuralı', 'Routing policy'),
    'onboarding.folder': ('İlk çalışma alanı klasörü (isteğe bağlı)', 'First workspace folder (optional)'),
    'onboarding.folder_help': ('Proje dizinine göre yol, örneğin web-sitem. Boş bırakırsanız genel ayarlar güncellenir.', 'Path inside your projects folder, for example my-site. Leave empty to update the global settings.'),
    'onboarding.workspace_type': ('Çalışma alanı türü', 'Workspace type'),
    'onboarding.integration_preview': ('Yerel CLI bağlantı örneklerini de gösterin (hiçbir dosya değişmez)', 'Also show native CLI integration snippets (no files change)'),
    'onboarding.plan': ('Planı hazırlayın', 'Prepare plan'),
    'onboarding.apply': ('Planı onaylayın ve uygulayın', 'Approve and apply plan'),
    'onboarding.plan_ready': ('Plan hazır. Değişiklikleri gözden geçirin ve onaylayın.', 'Plan ready. Review the changes and approve.'),
    'onboarding.plan_blocked': ('Plan uygulanamaz. Önce işaretli sorunları çözün.', 'The plan cannot be applied. Resolve the marked issues first.'),
    'onboarding.change_providers': ('Ajan izin listesi: {before} → {after}', 'Agent allowlist: {before} → {after}'),
    'onboarding.change_policy': ('Yönlendirme kuralı: {before} → {after}', 'Routing policy: {before} → {after}'),
    'onboarding.change_register': ('Yeni çalışma alanı kaydedilecek: {folder}', 'A new workspace will be registered: {folder}'),
    'onboarding.change_update': ('Mevcut çalışma alanı güncellenecek: {folder}', 'The existing workspace will be updated: {folder}'),
    'onboarding.change_global': ('Genel ayarlar güncellenecek', 'Global settings will be updated'),
    'onboarding.native_unchanged': ('Ajanların kendi ayar dosyaları değiştirilmez.', 'The agents’ own configuration files are not changed.'),
    'onboarding.digest': ('Plan özeti', 'Plan digest'),
    'onboarding.applied': ('Kurulum uygulandı.', 'Setup applied.'),
    'onboarding.workspace_ready': ('İlk çalışma alanı hazır.', 'Your first workspace is ready.'),
    'onboarding.workspace_missing': ('Henüz bir çalışma alanı yok.', 'No workspace yet.'),
    'onboarding.select_provider': ('En az bir ajan seçin.', 'Choose at least one agent.'),
    'error.onboarding_request': ('Kurulum isteği geçersiz.', 'The setup request is invalid.'),
    'error.onboarding_provider': ('Seçilen ajanlardan biri tanımlı değil.', 'One of the selected agents is not registered.'),
    'error.onboarding_policy': ('Yönlendirme kuralı geçersiz.', 'The routing policy is invalid.'),
    'error.onboarding_approval': ('Kurulum planı açıkça onaylanmalı.', 'The setup plan must be explicitly approved.'),
    'error.onboarding_blocked': ('Plan uygulanamadı. Ajanları yeniden doğrulayın ve planı gözden geçirin.', 'The plan could not be applied. Verify the agents again and review the plan.'),
    'error.onboarding_stale': ('Ayarlar veya doğrulama plan hazırlandıktan sonra değişti. Planı yeniden hazırlayın.', 'Settings or verification changed after preview. Prepare the plan again.'),
}

_CATALOGS = {
    lang: {key: texts[index] for key, texts in _TRANSLATIONS.items()}
    for index, lang in enumerate(LANGUAGES)
}


def normalize_language(value: object) -> str:
    candidate = value.strip().lower() if isinstance(value, str) else ""
    return candidate if candidate in LANGUAGES else DEFAULT_LANGUAGE


def normalize_ui_mode(value: object) -> str:
    candidate = value.strip().lower() if isinstance(value, str) else ""
    return candidate if candidate in UI_MODES else DEFAULT_UI_MODE


def get_catalog(lang: object = DEFAULT_LANGUAGE) -> dict[str, str]:
    return _CATALOGS[normalize_language(lang)].copy()


def check_catalogs(catalogs: Mapping[str, Mapping[str, str]] = _CATALOGS) -> bool:
    """Verify that both languages cover the same keys with nonblank translations."""
    return (
        set(catalogs) == set(LANGUAGES)
        and bool(catalogs["tr"])
        and catalogs["tr"].keys() == catalogs["en"].keys()
        and all(isinstance(text, str) and text.strip() for catalog in catalogs.values() for text in catalog.values())
    )


if not check_catalogs():
    raise ValueError("Panel locale catalogs are incomplete")


# Existing services and stored work rows use literal labels. Match known text
# at the presentation boundary so stored results and approval inputs stay intact.
_LEGACY = {
    text: key
    for key, pair in _TRANSLATIONS.items()
    if key.startswith(("error.", "phase.", "verification.", "review.", "wait.", "recovery."))
    for text in pair
    if "{" not in text
}
_LEGACY.update({
    "Geçerli bir dosya ekle.": "error.attachment",
    "PNG, JPEG veya WebP biçiminde bir görsel ekle.": "error.image_format",
    "Desteklenen bir metin dosyası veya görsel ekle.": "error.attachment_format",
    "Geçerli bir çalışma biçimi seç.": "error.workflow",
    "Autopilot için bir zaman seç.": "error.autopilot_time",
    "Bu iş dosya incelemesi istiyor. Proje veya klasör seç ya da dosyayı ekle.": "error.files_required",
    "Önümüzdeki 30 gün içinde bir zaman seç.": "error.time_range",
    "İş sırası dolu. Bir iş tamamlandığında tekrar dene.": "error.work_queue",
    "Geçerli bir değerlendirme seç.": "error.review_value",
    "Paylaşım önizlemesi değişti. Yeniden kontrol et.": "error.share_changed",
    "Bir proje klasörü seç.": "error.folder_missing",
    "İşin seçildiği klasör değişti. Yeni bir iş başlat.": "error.folder_changed",
    "Klasör çok büyük. Daha dar bir alt klasör seç.": "error.folder_size",
    "Klasör ağacı çok derin. Daha dar bir alt klasör seç.": "error.folder_depth",
    "İş tamamlanamadı. Yeniden deneyebilirsin.": "error.work_failed",
    "Görseli incele": "phase.image",
    "İşi planla": "phase.plan",
    "Bir çözüm hazırla": "phase.author",
    "İlk çözümü hazırla": "phase.candidate-a",
    "İkinci çözümü hazırla": "phase.candidate-b",
    "Üçüncü çözümü hazırla": "phase.candidate-c",
    "Dördüncü çözümü hazırla": "phase.candidate-d",
    "Riskleri incele": "phase.watch",
})
_COUNT_TEMPLATES = tuple(
    (key, field, re.compile(re.escape(_CATALOGS["tr"][key]).replace(re.escape("{" + field + "}"), r"([0-9]+)")))
    for key, field in (
        ("error.agent_count", "count"), ("error.independent_quota", "count"),
        ("error.step_timeout", "seconds"), ("phase.child", "count"), ("verification.subtask", "count"),
    )
) + (("error.agent_count", "count", re.compile(
    r"Bu çalışma biçimi için ([0-9]+) farklı ajan gerekiyor\. "
    r"Tek ajanla Analiz ekibi seçeneğini kullanabilirsin\."
)),)


def translate(lang: str, key: str, **values: object) -> str:
    return _CATALOGS[normalize_language(lang)][key].format(**values)


_ADMISSION_TEMPLATES = tuple(
    (key, re.compile(re.escape(_CATALOGS["en"][key])
                     .replace(r"\{provider\}", r"(?P<provider>'[\w.-]+')")
                     .replace(r"\{adapter\}", r"(?P<adapter>'[\w.-]+')")
                     .replace(r"\{usable\}", r"(?P<usable>[\d.]+)")
                     .replace(r"\{threshold\}", r"(?P<threshold>[\d.]+)")
                     .replace(r"\{settings\}", r"(?P<settings>\w+(?:, \w+)*)")
                     .replace(r"\{efforts\}", r"(?P<efforts>[\w-]+(?:, [\w-]+)*)")
                     .replace(r"\{fields\}", r"(?P<fields>\w+(?:, \w+)*)")))
    for key in ("admission.quota_reserve", "admission.quota_unknown", "admission.quota_threshold",
                "error.admission_settings_named", "error.unsupported_effort_supported",
                "error.unsupported_effort_none", "error.idempotency_policy_fields",
                "error.idempotency_worker_fields", "error.idempotency_plan_fields")
)


_TELEGRAM_SERVICE_KEYS = {pair[1]: key for key, pair in _TRANSLATIONS.items()
                          if key.startswith("telegram.service.")}


def translate_telegram_service(lang: str, detail: object) -> str:
    key = _TELEGRAM_SERVICE_KEYS.get(detail) if isinstance(detail, str) else None
    return translate(lang, key or "telegram.service.unknown")


def translate_service_text(lang: str, text: str) -> str:
    if key := _LEGACY.get(text):
        return translate(lang, key)
    for key, pattern in _ADMISSION_TEMPLATES:
        if match := pattern.fullmatch(text):
            return translate(lang, key, **match.groupdict())
    for key, field, pattern in _COUNT_TEMPLATES:
        if match := pattern.fullmatch(text):
            return translate(lang, key, **{field: match[1]})
    if len(text) > 4 and text[:4] in ("A · ", "B · "):
        return text[:4] + translate_service_text(lang, text[4:])
    return text


def english_job(job: dict[str, Any]) -> dict[str, Any]:
    # Translate only service labels, leaving the saved result and review details alone.
    if job.get("error"):
        job["error"] = translate_service_text("en", job["error"])
    for field in ("steps", "verification"):
        for item in job.get(field, ()):
            if isinstance(label := item.get("label"), str):
                item["label"] = " · ".join(translate_service_text("en", part) for part in label.split(" · "))
    if isinstance(wait := job.get("wait_reason"), dict):
        wait = dict(wait)
        if isinstance(wait.get("message_en"), str):
            wait["message"] = wait.pop("message_en")
        elif isinstance(wait.get("message"), str):
            wait["message"] = translate_service_text("en", wait["message"])
        job["wait_reason"] = wait
    if isinstance(summary := job.get("review_summary"), dict):
        summary = dict(summary)
        if isinstance(summary.get("notice_en"), str):
            summary["notice"] = summary.pop("notice_en")
        elif isinstance(summary.get("notice"), str):
            summary["notice"] = translate_service_text("en", summary["notice"])
        subjects = []
        for subject in summary.get("subjects") or ():
            if isinstance(subject, dict):
                item = dict(subject)
                if isinstance(item.get("reason_en"), str):
                    item["reason"] = item.pop("reason_en")
                elif isinstance(item.get("reason"), str):
                    item["reason"] = translate_service_text("en", item["reason"])
                subjects.append(item)
        summary["subjects"] = subjects
        job["review_summary"] = summary
    if isinstance(recovery := job.get("recovery"), dict):
        recovery = dict(recovery)
        for field in ("message", "reason"):
            en_key = f"{field}_en"
            if isinstance(recovery.get(en_key), str):
                recovery[field] = recovery.pop(en_key)
            elif isinstance(recovery.get(field), str):
                recovery[field] = translate_service_text("en", recovery[field])
        job["recovery"] = recovery
    for field in ("message", "reason"):
        en_key = f"{field}_en"
        if isinstance(job.get(en_key), str):
            job[field] = job.pop(en_key)
        elif isinstance(job.get(field), str):
            job[field] = translate_service_text("en", job[field])
    return job


_PREFERENCES_HTML = """
<label for="panel-language" data-i18n="ui.language">{{ui.language}}</label>
<select id="panel-language">
  <option value="tr">Türkçe</option>
  <option value="en">English</option>
</select>
<label for="panel-mode" data-i18n="ui.mode">{{ui.mode}}</label>
<select id="panel-mode">
  <option value="simple" data-i18n="ui.simple">{{ui.simple}}</option>
  <option value="expert" data-i18n="ui.expert">{{ui.expert}}</option>
</select>
<p id="preferences-note" role="status"></p>
"""


def localize_html(template: str) -> bytes:
    return re.sub(
        r"\{\{([\w.-]+)\}\}", lambda match: html.escape(_CATALOGS[DEFAULT_LANGUAGE][match[1]]),
        template.replace("{preferences}", _PREFERENCES_HTML).replace("{update_dialog}", _UPDATE_HTML),
    ).encode("utf-8")


_UPDATE_HTML = """
<dialog id="update-dialog" aria-labelledby="update-title">
  <h2 id="update-title"></h2>
  <div id="update-choice" class="update-actions">
    <button type="button" id="update-instructions" data-i18n="update.instructions">{{update.instructions}}</button>
    <button type="button" id="update-continue" data-i18n="update.continue">{{update.continue}}</button>
  </div>
  <div id="update-details" hidden>
    <p data-i18n="update.pending">{{update.pending}}</p>
    <p id="update-local" data-i18n="update.local">{{update.local}}</p>
    <p data-i18n="update.supervisor">{{update.supervisor}}</p>
    <p><a href="https://github.com/oksoko-ai/oksoko/blob/main/AI_INSTALL.md" target="_blank" rel="noopener noreferrer" data-i18n="update.guide">{{update.guide}}</a></p>
    <p><a id="update-release" target="_blank" rel="noopener noreferrer" data-i18n="update.release">{{update.release}}</a></p>
    <button type="button" id="update-back" data-i18n="update.back">{{update.back}}</button>
  </div>
</dialog>
"""

UPDATE_CSS = b"""
#update-dialog { width: min(32rem, calc(100% - 2rem)); padding: 1.25rem; border: 1px solid var(--rule); border-radius: .7rem; background: var(--surface); color: var(--ink); }
#update-dialog::backdrop { background: rgb(0 0 0 / .45); }
#update-dialog a { color: var(--accent); }
.update-actions:not([hidden]) { display: flex; flex-wrap: wrap; gap: .5rem; }
"""


_BROWSER_JS = """
'use strict';

const panelLocale = {
  language: 'tr',
  mode: 'simple',
  catalog: DEFAULT_CATALOG,

  get expert() {
    return this.mode === 'expert';
  },

  headers() {
    return {'Accept-Language': this.language, 'X-Oksoko-UI-Mode': this.mode};
  },

  apply(preferences) {
    this.language = preferences.lang;
    this.mode = preferences.mode;
    this.catalog = preferences.catalog;
    document.documentElement.lang = this.language;
    for (const node of document.querySelectorAll('[data-i18n]')) node.textContent = t(node.dataset.i18n);
    for (const attr of ['aria-label', 'placeholder', 'data-prompt']) {
      for (const node of document.querySelectorAll('[data-i18n-' + attr + ']')) {
        node.setAttribute(attr, t(node.getAttribute('data-i18n-' + attr)));
      }
    }
    for (const node of document.querySelectorAll('[data-expert]')) node.hidden = !this.expert;
    document.getElementById('panel-language').value = this.language;
    document.getElementById('panel-mode').value = this.mode;
  },

  bind(request, onChange, sessionOwner) {
    const language = document.getElementById('panel-language');
    const mode = document.getElementById('panel-mode');
    const note = document.getElementById('preferences-note');
    async function save() {
      const owner = sessionOwner();
      language.disabled = mode.disabled = true;
      note.textContent = '';
      try {
        const preferences = await request('/api/ui/preferences', {lang: language.value, mode: mode.value});
        if (owner !== sessionOwner()) return;
        panelLocale.apply(preferences);
        onChange();
      } catch (error) {
        if (owner !== sessionOwner()) return;
        language.value = panelLocale.language;
        mode.value = panelLocale.mode;
        note.textContent = error.message;
      } finally {
        language.disabled = mode.disabled = false;
      }
    }
    language.addEventListener('change', save);
    mode.addEventListener('change', save);
  },

  date(value) {
    return new Intl.DateTimeFormat(this.language, {dateStyle: 'medium', timeStyle: 'short'}).format(value);
  },

  number(value) {
    return new Intl.NumberFormat(this.language, {maximumFractionDigits: 2}).format(value);
  },

  percent(value) {
    return new Intl.NumberFormat(this.language, {style: 'percent', maximumFractionDigits: 1}).format(value / 100);
  },

  quotaName(value) {
    if (value === 'Gemini Models') return t('quota.gemini_models');
    if (value === 'Claude and GPT models') return t('quota.claude_gpt_models');
    return value;
  },

  renderExpert(host, expert) {
    host.replaceChildren();
    if (!this.expert || !expert) return;
    const append = (parent, tag, text) => {
      const item = document.createElement(tag);
      item.textContent = text;
      parent.append(item);
      return item;
    };
    const agents = expert.eligible_agents.join(', ') || t('panel.no_agents');
    append(host, 'p', t('panel.eligible_agents') + ' · ' + agents);
    append(host, 'p', t('panel.routing_policy') + ' · ' + expert.routing_policy);
    for (const pool of expert.quota_pools) {
      const details = append(host, 'details', '');
      append(details, 'summary', t('panel.quota_pool') + ' · ' + pool.name);
      const list = append(details, 'ul', '');
      for (const window of pool.windows) {
        const fields = [this.quotaName(window.name)];
        if (window.remaining_pct !== null) fields.push(t('panel.remaining', {percent: this.percent(window.remaining_pct)}));
        if (window.reset_at) fields.push(t('panel.reset', {date: this.date(new Date(window.reset_at))}));
        append(list, 'li', fields.join(' · '));
      }
      if (!pool.windows.length) append(list, 'li', t('panel.no_windows'));
    }
  }
};

function t(key, values = {}, fallback = key) {
  return (panelLocale.catalog[key] ?? fallback).replace(/\\{(\\w+)\\}/g, (match, name) => values[name] ?? match);
}

const panelUpdates = (() => {
  const element = id => document.getElementById(id);
  const used = new Set();
  let owner;
  let known;
  let pending;

  function usedInSession(key) {
    if (used.has(key)) return true;
    try { return sessionStorage.getItem(key) === '1'; } catch { return false; }
  }

  function remember(key) {
    used.add(key);
    try { sessionStorage.setItem(key, '1'); } catch { /* Keep the in-page fallback. */ }
  }

  async function start(read) {
    const session = owner = {};
    known = undefined;
    const refreshKey = 'oksoko.update.refreshed';
    async function check(path) {
      try {
        const status = await read(path);
        if (owner === session) known = status;
      } catch { /* A status check can fail independently of a submission. */ }
    }
    await check('/api/update');
    if (owner !== session || usedInSession(refreshKey)) return;
    remember(refreshKey);
    await check('/api/update?refresh=1');
  }

  function finish(proceed) {
    if (!pending) return;
    const resolve = pending;
    pending = undefined;
    element('update-dialog').close();
    resolve(proceed);
  }

  function reset() {
    owner = known = undefined;
    finish(false);
  }

  function confirmSubmission() {
    if (pending) return false;
    const status = known;
    if (status?.status !== 'available' || !status.latest_version) return true;
    const seen = 'oksoko.update.seen.' + status.latest_version;
    if (usedInSession(seen)) return true;
    const dialog = element('update-dialog');
    if (typeof dialog?.showModal !== 'function') return true;

    const choice = element('update-choice');
    const details = element('update-details');
    const back = element('update-back');
    const proceed = element('update-continue');
    const guidance = element('update-local');
    const releases = 'https://github.com/oksoko-ai/oksoko/releases';
    const tag = /^https:\\/\\/github\\.com\\/oksoko-ai\\/oksoko\\/releases\\/tag\\/[a-z0-9._%+-]+$/i;
    element('update-release').href = tag.test(status.release_url) ? status.release_url : releases;
    element('update-title').textContent = t('update.available', {version: status.latest_version});
    guidance.dataset.i18n = status.apply_supported ? 'update.local' : 'update.manual';
    guidance.textContent = t(guidance.dataset.i18n);
    choice.hidden = false;
    details.hidden = true;
    element('update-instructions').onclick = () => {
      choice.hidden = true;
      details.hidden = false;
      back.focus();
    };
    proceed.onclick = () => { if (!choice.hidden) finish(true); };
    back.onclick = () => finish(false);
    dialog.oncancel = event => { event.preventDefault(); finish(false); };
    dialog.showModal();
    proceed.focus();
    remember(seen);
    return new Promise(resolve => { pending = resolve; });
  }

  return {start, reset, confirmSubmission};
})();
"""

BROWSER_I18N = (
    _BROWSER_JS.replace("DEFAULT_CATALOG", json.dumps(_CATALOGS[DEFAULT_LANGUAGE])).encode("utf-8"),
    "application/javascript; charset=utf-8",
)
