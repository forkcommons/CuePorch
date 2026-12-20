"""Built-in viewer language labels."""

WATCH_KEYS = (
    "explore", "feed", "watch_later", "liked_videos", "collections", "groups", "viewer_account", "dark_mode",
    "light_mode", "showcases", "my_library", "back_to_watch", "no_public_showcases", "tags", "help", "accessibility",
)
VIEWER_KEYS = ("language", "browser_language", "save_viewing_preferences")
FEED_KEYS = (
    "sign_in_feed", "manage_feed", "unfollow", "sign_in_manage", "videos", "appearances",
    "likes", "save_activity", "empty_follows", "empty_creators", "feed_pages", "previous_page", "next_page",
)

WATCH = {
    "en": ("Explore", "Feed", "Watch Later", "Liked videos", "Collections", "Groups", "Viewer account", "Dark mode",
           "Light mode", "Showcases", "My library", "Back to Watch", "No public showcases are available.", "Tags", "Help", "Accessibility"),
    "fr": ("Explorer", "Fil", "À regarder plus tard", "Vidéos aimées", "Collections", "Groupes", "Compte du spectateur", "Mode sombre",
           "Mode clair", "Vitrines", "Ma bibliothèque", "Retour à Regarder", "Aucune vitrine publique n’est disponible.", "Étiquettes", "Aide", "Accessibilité"),
    "es": ("Explorar", "Feed", "Ver más tarde", "Vídeos que me gustan", "Colecciones", "Grupos", "Cuenta del espectador", "Modo oscuro",
           "Modo claro", "Escaparates", "Mi biblioteca", "Volver a Ver", "No hay escaparates públicos disponibles.", "Etiquetas", "Ayuda", "Accesibilidad"),
    "de": ("Entdecken", "Feed", "Später ansehen", "Mit „Gefällt mir“ markierte Videos", "Sammlungen", "Gruppen", "Zuschauerkonto", "Dunkelmodus",
           "Heller Modus", "Showcases", "Meine Bibliothek", "Zurück zu Ansehen", "Es sind keine öffentlichen Showcases verfügbar.", "Tags", "Hilfe", "Barrierefreiheit"),
    "pt-BR": ("Explorar", "Feed", "Assistir mais tarde", "Vídeos curtidos", "Coleções", "Grupos", "Conta do espectador", "Modo escuro",
              "Modo claro", "Vitrines", "Minha biblioteca", "Voltar para Assistir", "Nenhuma vitrine pública está disponível.", "Tags", "Ajuda", "Acessibilidade"),
    "ko": ("탐색", "피드", "나중에 볼 동영상", "좋아요 표시한 동영상", "컬렉션", "그룹", "시청자 계정", "다크 모드",
           "라이트 모드", "쇼케이스", "내 보관함", "시청으로 돌아가기", "사용 가능한 공개 쇼케이스가 없습니다.", "태그", "도움말", "접근성"),
    "ja": ("探索", "フィード", "後で見る", "高評価した動画", "コレクション", "グループ", "視聴者アカウント", "ダークモード",
           "ライトモード", "ショーケース", "マイライブラリ", "視聴に戻る", "公開されているショーケースはありません。", "タグ", "ヘルプ", "アクセシビリティ")
}
VIEWER = {
    "en": ("Language", "Use browser language", "Save viewing preferences"),
    "fr": ("Langue", "Utiliser la langue du navigateur", "Enregistrer les préférences de visionnage"),
    "es": ("Idioma", "Usar idioma del navegador", "Guardar preferencias de visualización"),
    "de": ("Sprache", "Browsersprache verwenden", "Wiedergabeeinstellungen speichern"),
    "pt-BR": ("Idioma", "Usar o idioma do navegador", "Salvar preferências de visualização"),
    "ko": ("언어", "브라우저 언어 사용", "시청 환경설정 저장"),
    "ja": ("言語", "ブラウザの言語を使用", "視聴設定を保存")
}

FEED = {
    "en": (
        "Sign in to see your feed",
        "Manage your feed",
        "Unfollow {name}",
        "Sign in to manage",
        "Videos",
        "Appearances",
        "Likes",
        "Save activity preferences",
        "No public videos from your follows.",
        "No public videos from creators you follow.",
        "Feed pages",
        "Previous page",
        "Next page",
    ),
    "fr": (
        "Connectez-vous pour voir votre fil",
        "Gérer votre fil",
        "Ne plus suivre {name}",
        "Connectez-vous pour gérer",
        "Vidéos",
        "Apparitions",
        "J’aime",
        "Enregistrer les préférences d’activité",
        "Aucune vidéo publique de vos abonnements.",
        "Aucune vidéo publique des créateurs que vous suivez.",
        "Pages du fil",
        "Page précédente",
        "Page suivante",
    ),
    "es": (
        "Inicia sesión para ver tu feed",
        "Administra tu feed",
        "Dejar de seguir a {name}",
        "Inicia sesión para administrar",
        "Videos",
        "Apariciones",
        "Me gusta",
        "Guardar preferencias de actividad",
        "No hay videos públicos de las cuentas que sigues.",
        "No hay videos públicos de los creadores que sigues.",
        "Páginas del feed",
        "Página anterior",
        "Página siguiente",
    ),
    "de": (
        "Melde dich an, um deinen Feed zu sehen",
        "Deinen Feed verwalten",
        "{name} nicht mehr folgen",
        "Melde dich an, um zu verwalten",
        "Videos",
        "Auftritte",
        "Gefällt mir",
        "Aktivitätseinstellungen speichern",
        "Keine öffentlichen Videos von Konten, denen du folgst.",
        "Keine öffentlichen Videos von Creators, denen du folgst.",
        "Feed-Seiten",
        "Vorherige Seite",
        "Nächste Seite",
    ),
    "pt-BR": (
        "Entre para ver seu feed",
        "Gerencie seu feed",
        "Deixar de seguir {name}",
        "Entre para gerenciar",
        "Vídeos",
        "Aparições",
        "Curtidas",
        "Salvar preferências de atividade",
        "Nenhum vídeo público de quem você segue.",
        "Nenhum vídeo público dos criadores que você segue.",
        "Páginas do feed",
        "Página anterior",
        "Próxima página",
    ),
    "ko": (
        "피드를 보려면 로그인하세요",
        "피드 관리",
        "{name} 팔로우 취소",
        "관리하려면 로그인하세요",
        "동영상",
        "출연",
        "좋아요",
        "활동 환경설정 저장",
        "팔로우한 사용자의 공개 동영상이 없습니다.",
        "팔로우하는 크리에이터의 공개 동영상이 없습니다.",
        "피드 페이지",
        "이전 페이지",
        "다음 페이지",
    ),
    "ja": (
        "フィードを表示するにはログインしてください",
        "フィードを管理",
        "{name}のフォローを解除",
        "管理するにはログインしてください",
        "動画",
        "出演",
        "高評価",
        "アクティビティ設定を保存",
        "フォロー中のユーザーの公開動画はありません。",
        "フォローしているクリエイターの公開動画はありません。",
        "フィードページ",
        "前のページ",
        "次のページ",
    ),
}


FEEDBACK = {
    "Could not update your follows.": (
        "Could not update your follows.",
        "Impossible de mettre à jour vos abonnements.",
        "No se pudieron actualizar tus seguidos.",
        "Deine Follows konnten nicht aktualisiert werden.",
        "Não foi possível atualizar quem você segue.",
        "팔로우를 업데이트할 수 없습니다.",
        "フォローを更新できませんでした。"
    ),
    "Could not load your follow status.": (
        "Could not load your follow status.",
        "Impossible de charger votre statut d’abonnement.",
        "No se pudo cargar tu estado de seguimiento.",
        "Dein Follow-Status konnte nicht geladen werden.",
        "Não foi possível carregar seu status de seguidor.",
        "팔로우 상태를 불러올 수 없습니다.",
        "フォロー状態を読み込めませんでした。"
    ),
    "Could not unfollow creator.": (
        "Could not unfollow creator.",
        "Impossible de ne plus suivre le créateur.",
        "No se pudo dejar de seguir al creador.",
        "Der Creator konnte nicht entfolgt werden.",
        "Não foi possível deixar de seguir o criador.",
        "크리에이터 팔로우를 취소할 수 없습니다.",
        "クリエイターのフォローを解除できませんでした。"
    ),
    "Could not save preferences.": (
        "Could not save preferences.",
        "Impossible d’enregistrer les préférences.",
        "No se pudieron guardar las preferencias.",
        "Einstellungen konnten nicht gespeichert werden.",
        "Não foi possível salvar as preferências.",
        "환경설정을 저장할 수 없습니다.",
        "設定を保存できませんでした。"
    )
}


CATALOG_NAV_KEYS = (
    "watch", "staff_picks", "categories", "channels", "public_videos", "search_channels", "search_public", "search",
)
CATALOG_RESULT_KEYS = (
    "video_categories", "channel_categories", "all_categories", "follow_this_category", "sign_in_follow_category",
    "follow_category", "unfollow_category", "no_results", "no_staff_picks", "no_public_channels",
    "no_public_videos", "results_pages",
)
CATALOG_PICK_KEYS = ("previous_pick", "next_pick", "pick_count")

CATALOG_NAV = {
    "en": ("Watch", "Staff Picks", "Categories", "Channels", "Public videos", "Search channels", "Search public videos", "Search"),
    "fr": ("Regarder", "Sélections de l'équipe", "Catégories", "Chaînes", "Vidéos publiques", "Rechercher des chaînes", "Rechercher des vidéos publiques", "Rechercher"),
    "es": ("Ver", "Selecciones del personal", "Categorías", "Canales", "Vídeos públicos", "Buscar canales", "Buscar vídeos públicos", "Buscar"),
    "de": ("Ansehen", "Team-Empfehlungen", "Kategorien", "Kanäle", "Öffentliche Videos", "Kanäle suchen", "Öffentliche Videos suchen", "Suchen"),
    "pt-BR": ("Assistir", "Escolhas da equipe", "Categorias", "Canais", "Vídeos públicos", "Pesquisar canais", "Pesquisar vídeos públicos", "Pesquisar"),
    "ko": ("시청", "직원 추천", "카테고리", "채널", "공개 동영상", "채널 검색", "공개 동영상 검색", "검색"),
    "ja": ("視聴", "スタッフのおすすめ", "カテゴリ", "チャンネル", "公開動画", "チャンネルを検索", "公開動画を検索", "検索"),
}


CATALOG_RESULTS = {
    "en": ("Video categories", "Channel categories", "All categories", "Follow this category", "Sign in to follow this category", "Follow category", "Unfollow category", "No results. Try a different search.", "No Staff Picks have been selected.", "No public channels are available.", "No public videos are available.", "Results pages"),
    "fr": ("Catégories de vidéos", "Catégories de chaînes", "Toutes les catégories", "Suivre cette catégorie", "Connectez-vous pour suivre cette catégorie", "Suivre la catégorie", "Ne plus suivre la catégorie", "Aucun résultat. Essayez une autre recherche.", "Aucune sélection de l’équipe n’a été choisie.", "Aucune chaîne publique n’est disponible.", "Aucune vidéo publique n’est disponible.", "Pages de résultats"),
    "es": ("Categorías de videos", "Categorías de canales", "Todas las categorías", "Seguir esta categoría", "Inicia sesión para seguir esta categoría", "Seguir categoría", "Dejar de seguir categoría", "No hay resultados. Prueba otra búsqueda.", "No se han seleccionado recomendaciones del personal.", "No hay canales públicos disponibles.", "No hay videos públicos disponibles.", "Páginas de resultados"),
    "de": ("Videokategorien", "Kanalkategorien", "Alle Kategorien", "Dieser Kategorie folgen", "Melde dich an, um dieser Kategorie zu folgen", "Kategorie folgen", "Kategorie nicht mehr folgen", "Keine Ergebnisse. Versuche eine andere Suche.", "Es wurden keine Redaktionstipps ausgewählt.", "Keine öffentlichen Kanäle verfügbar.", "Keine öffentlichen Videos verfügbar.", "Ergebnisseiten"),
    "pt-BR": ("Categorias de vídeos", "Categorias de canais", "Todas as categorias", "Seguir esta categoria", "Faça login para seguir esta categoria", "Seguir categoria", "Deixar de seguir categoria", "Nenhum resultado. Tente outra pesquisa.", "Nenhuma escolha da equipe foi selecionada.", "Não há canais públicos disponíveis.", "Não há vídeos públicos disponíveis.", "Páginas de resultados"),
    "ko": ("동영상 카테고리", "채널 카테고리", "모든 카테고리", "이 카테고리 팔로우", "이 카테고리를 팔로우하려면 로그인하세요", "카테고리 팔로우", "카테고리 팔로우 취소", "검색 결과가 없습니다. 다른 검색어를 사용해 보세요.", "선택된 직원 추천이 없습니다.", "사용 가능한 공개 채널이 없습니다.", "사용 가능한 공개 동영상이 없습니다.", "결과 페이지"),
    "ja": ("動画カテゴリ", "チャンネルカテゴリ", "すべてのカテゴリ", "このカテゴリをフォロー", "このカテゴリをフォローするにはログインしてください", "カテゴリをフォロー", "カテゴリのフォローを解除", "結果がありません。別の検索をお試しください。", "スタッフのおすすめは選択されていません。", "利用できる公開チャンネルはありません。", "利用できる公開動画はありません。", "結果ページ"),
}


CATALOG_PICKS = {
    "en": ("Previous pick", "Next pick", "{current} of {total}"),
    "fr": ("Choix précédent", "Choix suivant", "{current} sur {total}"),
    "es": ("Selección anterior", "Selección siguiente", "{current} de {total}"),
    "de": ("Vorherige Auswahl", "Nächste Auswahl", "{current} von {total}"),
    "pt-BR": ("Escolha anterior", "Próxima escolha", "{current} de {total}"),
    "ko": ("이전 선택", "다음 선택", "{total}개 중 {current}"),
    "ja": ("前の選択", "次の選択", "{total}件中{current}件目"),
}


PLAYER_CORE_KEYS = (
    "controls", "play", "pause", "position", "mute", "unmute", "volume", "captions", "off", "speed", "pip", "fullscreen",
)

PLAYER_CORE = {
    "en": ("Video controls", "Play", "Pause", "Position", "Mute", "Unmute", "Volume", "Captions", "Off", "Speed", "Picture in picture", "Fullscreen"),
    "fr": ("Commandes vidéo", "Lecture", "Pause", "Position", "Couper le son", "Rétablir le son", "Volume", "Sous-titres", "Désactivé", "Vitesse", "Image dans l'image", "Plein écran"),
    "es": ("Controles de vídeo", "Reproducir", "Pausa", "Posición", "Silenciar", "Activar sonido", "Volumen", "Subtítulos", "Desactivado", "Velocidad", "Imagen en imagen", "Pantalla completa"),
    "de": ("Videosteuerung", "Wiedergabe", "Pause", "Position", "Stummschalten", "Ton einschalten", "Lautstärke", "Untertitel", "Aus", "Geschwindigkeit", "Bild-in-Bild", "Vollbild"),
    "pt-BR": ("Controles de vídeo", "Reproduzir", "Pausar", "Posição", "Silenciar", "Ativar som", "Volume", "Legendas", "Desativado", "Velocidade", "Imagem em imagem", "Tela cheia"),
    "ko": ("동영상 컨트롤", "재생", "일시정지", "위치", "음소거", "음소거 해제", "볼륨", "자막", "꺼짐", "속도", "화면 속 화면", "전체 화면"),
    "ja": ("動画コントロール", "再生", "一時停止", "位置", "ミュート", "ミュート解除", "音量", "字幕", "オフ", "速度", "ピクチャー イン ピクチャー", "全画面表示"),
}

WATCH_PLAYER_KEYS = ("catalog", "chapters", "share_video", "video_link", "copy_link", "embed_code", "copy_embed",
                     "dismiss_registration", "video_password", "watch_video", "support",
                     "report_video", "report_details", "report_send", "report_received", "report_case", "report_key",
                     "report_copy", "report_failed", "report_copied",
                     "share_email", "share_bluesky", "share_threads", "share_pinterest", "share_reddit",
                     "share_whatsapp", "share_sms", "close")
WATCH_PLAYER = {
    "en": ("Video catalog", "Chapters", "Share video", "Video link", "Copy link", "Embed code", "Copy embed code", "Dismiss registration", "Video password", "Watch video", "Report an issue or appeal",
           "Report video", "Describe the problem", "Send report", "Report received.", "Case", "Private case key", "Copy case details", "The report could not be sent. Try again.", "Case details copied.",
           "Email", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "Text message", "Close"),
    "es": ("Catálogo de vídeos", "Capítulos", "Compartir vídeo", "Enlace al vídeo", "Copiar enlace", "Código de inserción", "Copiar código de inserción", "Cerrar registro", "Contraseña del vídeo", "Ver vídeo", "Informar de un problema o presentar una apelación",
           "Denunciar vídeo", "Describe el problema", "Enviar denuncia", "Denuncia recibida.", "Caso", "Clave privada del caso", "Copiar datos del caso", "No se pudo enviar la denuncia. Inténtalo de nuevo.", "Datos del caso copiados.",
           "Correo electrónico", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "Mensaje de texto", "Cerrar"),
    "fr": ("Catalogue vidéo", "Chapitres", "Partager la vidéo", "Lien de la vidéo", "Copier le lien", "Code d’intégration", "Copier le code d’intégration", "Fermer l’inscription", "Mot de passe de la vidéo", "Regarder la vidéo", "Signaler un problème ou faire appel",
           "Signaler la vidéo", "Décrivez le problème", "Envoyer le signalement", "Signalement reçu.", "Dossier", "Clé privée du dossier", "Copier les détails du dossier", "Le signalement n’a pas pu être envoyé. Réessayez.", "Détails du dossier copiés.",
           "E-mail", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "SMS", "Fermer"),
    "de": ("Videokatalog", "Kapitel", "Video teilen", "Videolink", "Link kopieren", "Einbettungscode", "Einbettungscode kopieren", "Anmeldung schließen", "Videopasswort", "Video ansehen", "Problem melden oder Einspruch einlegen",
           "Video melden", "Beschreibe das Problem", "Meldung senden", "Meldung erhalten.", "Fall", "Privater Fallschlüssel", "Falldetails kopieren", "Die Meldung konnte nicht gesendet werden. Versuche es erneut.", "Falldetails kopiert.",
           "E-Mail", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "SMS", "Schließen"),
    "pt-BR": ("Catálogo de vídeos", "Capítulos", "Compartilhar vídeo", "Link do vídeo", "Copiar link", "Código de incorporação", "Copiar código de incorporação", "Fechar cadastro", "Senha do vídeo", "Assistir ao vídeo", "Informar um problema ou recorrer",
              "Denunciar vídeo", "Descreva o problema", "Enviar denúncia", "Denúncia recebida.", "Caso", "Chave privada do caso", "Copiar dados do caso", "Não foi possível enviar a denúncia. Tente novamente.", "Dados do caso copiados.",
              "E-mail", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "SMS", "Fechar"),
    "ko": ("동영상 목록", "챕터", "동영상 공유", "동영상 링크", "링크 복사", "삽입 코드", "삽입 코드 복사", "등록 닫기", "동영상 비밀번호", "동영상 보기", "문제 신고 또는 이의 제기",
           "동영상 신고", "문제를 설명하세요", "신고 보내기", "신고가 접수되었습니다.", "사례", "비공개 사례 키", "사례 정보 복사", "신고를 보낼 수 없습니다. 다시 시도하세요.", "사례 정보를 복사했습니다.",
           "이메일", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "문자 메시지", "닫기"),
    "ja": ("動画カタログ", "チャプター", "動画を共有", "動画リンク", "リンクをコピー", "埋め込みコード", "埋め込みコードをコピー", "登録を閉じる", "動画のパスワード", "動画を見る", "問題を報告または異議を申し立てる",
           "動画を報告", "問題を説明してください", "報告を送信", "報告を受け付けました。", "ケース", "非公開ケースキー", "ケース情報をコピー", "報告を送信できませんでした。もう一度お試しください。", "ケース情報をコピーしました。",
           "メール", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "SMS", "閉じる"),
}

VIEWING_CONTROL_KEYS = ('playback_quality', 'standard_sdr', 'dolby_compatible', 'panorama_canvas', 'panorama_hint',
                        'panorama_reset', 'watch_flat', 'explore_panorama', 'panorama_unavailable')
VIEWING_CONTROL_LABELS = {
    'en': ('Playback quality', 'Standard (SDR)', 'Dolby Vision (compatible devices)', 'Panoramic view',
           'Drag or use arrow keys to look around.', 'Reset view', 'Watch flat', 'Explore panorama',
           'Panoramic rendering is unavailable. Flat playback is available.'),
    'es': ('Calidad de reproducción', 'Estándar (SDR)', 'Dolby Vision (dispositivos compatibles)', 'Vista panorámica',
           'Arrastra o usa las teclas de flecha para mirar alrededor.', 'Restablecer vista', 'Ver en plano',
           'Explorar panorama', 'La renderización panorámica no está disponible. La reproducción plana está disponible.'),
    'fr': ('Qualité de lecture', 'Standard (SDR)', 'Dolby Vision (appareils compatibles)', 'Vue panoramique',
           'Faites glisser ou utilisez les touches fléchées pour regarder autour.', 'Réinitialiser la vue',
           'Regarder à plat', 'Explorer le panorama',
           'Le rendu panoramique est indisponible. La lecture à plat est disponible.'),
    'de': ('Wiedergabequalität', 'Standard (SDR)', 'Dolby Vision (kompatible Geräte)', 'Panoramaansicht',
           'Ziehen oder Pfeiltasten verwenden, um sich umzusehen.', 'Ansicht zurücksetzen', 'Flach ansehen',
           'Panorama erkunden', 'Panoramadarstellung ist nicht verfügbar. Flache Wiedergabe ist verfügbar.'),
    'pt-BR': ('Qualidade de reprodução', 'Padrão (SDR)', 'Dolby Vision (dispositivos compatíveis)',
              'Visualização panorâmica', 'Arraste ou use as teclas de seta para olhar ao redor.',
              'Redefinir visualização', 'Assistir em plano', 'Explorar panorama',
              'A renderização panorâmica não está disponível. A reprodução plana está disponível.'),
    'ko': ('재생 품질', '표준 (SDR)', 'Dolby Vision (호환 기기)', '파노라마 보기',
           '주변을 보려면 드래그하거나 화살표 키를 사용하세요.', '보기 재설정', '평면으로 보기',
           '파노라마 탐색', '파노라마 렌더링을 사용할 수 없습니다. 평면 재생을 사용할 수 있습니다.'),
    'ja': ('再生品質', '標準 (SDR)', 'Dolby Vision (対応デバイス)', 'パノラマビュー',
           '周囲を見るにはドラッグするか矢印キーを使用してください。', '表示をリセット', '平面で見る',
           'パノラマを探索', 'パノラマレンダリングは利用できません。平面再生は利用可能です。'),
}
