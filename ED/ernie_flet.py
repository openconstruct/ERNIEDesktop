import flet as ft
import httpx
import asyncio
import json
import time
import os
import base64
from datetime import datetime
from pypdf import PdfReader
from docx import Document
import io

# Configuration
MODEL_SERVER_URL = os.getenv("MODEL_SERVER_URL", "http://127.0.0.1:8080")
SEARCH_API_URL = os.getenv("SEARCH_API_URL", "http://127.0.0.1:8000")
CHARS_PER_TOKEN = 4

class MessageNode:
    def __init__(self, role, content, id, parent_id=None, llm_content=None, query=None, results=None):
        self.role = role
        self.content = content
        self.llm_content = llm_content or content
        self.id = id
        self.parent_id = parent_id
        self.children = []
        self.active_child_index = 0
        self.timestamp = time.time()
        self.query = query  # For search messages
        self.results = results  # For search messages

class ConversationTree:
    def __init__(self):
        self.messages = {}  # id -> MessageNode
        self.root = None
        self.current_leaf = None

    def add_message(self, role, content, id, llm_content=None, query=None, results=None):
        node = MessageNode(role, content, id, parent_id=self.current_leaf, llm_content=llm_content, query=query, results=results)
        self.messages[id] = node
        if self.current_leaf:
            parent = self.messages[self.current_leaf]
            parent.children.append(id)
            parent.active_child_index = len(parent.children) - 1
        else:
            self.root = id
        self.current_leaf = id
        return node

    def get_active_path(self):
        if not self.root:
            return []
        path = []
        current_id = self.root
        while current_id:
            node = self.messages[current_id]
            path.append(node)
            if not node.children:
                break
            current_id = node.children[node.active_child_index]
        return path

    def to_dict(self):
        return {
            "root": self.root,
            "current_leaf": self.current_leaf,
            "messages": {id: {
                "role": n.role,
                "content": n.content,
                "llm_content": n.llm_content,
                "id": n.id,
                "parent_id": n.parent_id,
                "children": n.children,
                "active_child_index": n.active_child_index,
                "timestamp": n.timestamp,
                "query": n.query,
                "results": n.results
            } for id, n in self.messages.items()}
        }

    @classmethod
    def from_dict(cls, data):
        tree = cls()
        tree.root = data.get("root")
        tree.current_leaf = data.get("current_leaf")
        for id, m in data.get("messages", {}).items():
            node = MessageNode(m["role"], m["content"], m["id"], m.get("parent_id"), m.get("llm_content"), m.get("query"), m.get("results"))
            node.children = m.get("children", [])
            node.active_child_index = m.get("active_child_index", 0)
            node.timestamp = m.get("timestamp", time.time())
            tree.messages[id] = node
        return tree

async def main(page: ft.Page):
    page.title = "ERNIE Desktop"
    page.theme_mode = ft.ThemeMode.LIGHT
    page.padding = 0
    page.spacing = 0

    # State
    tree = ConversationTree()
    message_counter = 0
    loaded_documents = []
    pending_search_contexts = []
    session_tokens_decoded = 0
    session_generation_time_ms = 0

    # Components
    chat_container = ft.Column(expand=True, scroll=ft.ScrollMode.ALWAYS)

    def get_next_id():
        nonlocal message_counter
        id = f"msg-{message_counter}"
        message_counter += 1
        return id

    async def update_status_bar(text, color=ft.Colors.BLUE):
        status_bar.value = text
        status_bar.color = color
        await page.update_async()

    async def check_health():
        async with httpx.AsyncClient() as client:
            try:
                r1 = await client.get(f"{MODEL_SERVER_URL}/health", timeout=2)
                model_status_dot.bgcolor = ft.Colors.GREEN if r1.status_code == 200 else ft.Colors.RED
            except:
                model_status_dot.bgcolor = ft.Colors.RED

            try:
                r2 = await client.get(f"{SEARCH_API_URL}/health", timeout=2)
                api_status_dot.bgcolor = ft.Colors.GREEN if r2.status_code == 200 else ft.Colors.RED
            except:
                api_status_dot.bgcolor = ft.Colors.RED
        await page.update_async()

    async def update_telemetry():
        async with httpx.AsyncClient() as client:
            try:
                r = await client.get(f"{SEARCH_API_URL}/telemetry/power", timeout=2)
                if r.status_code == 200:
                    data = r.json()
                    power_text.value = f"{data.get('watts', '--')} W"
                    ram_text.value = f"{data.get('ram_percent', '--')}%"
                    cpu_text.value = f"{data.get('cpu_usage_percent', '--')}%"
                    temp_text.value = f"{data.get('cpu_temp_c', '--')}°C"
                    vram_text.value = f"{data.get('vram_percent', '--')}%" if data.get('vram_percent') else "--"
            except:
                pass
        await page.update_async()

    async def health_telemetry_loop():
        while True:
            await check_health()
            await update_telemetry()
            await asyncio.sleep(8)

    # UI Elements
    model_status_dot = ft.Container(width=10, height=10, border_radius=5, bgcolor=ft.Colors.GREY)
    api_status_dot = ft.Container(width=10, height=10, border_radius=5, bgcolor=ft.Colors.GREY)

    power_text = ft.Text("--", size=12, weight=ft.FontWeight.BOLD)
    ram_text = ft.Text("--", size=12, weight=ft.FontWeight.BOLD)
    cpu_text = ft.Text("--", size=12, weight=ft.FontWeight.BOLD)
    temp_text = ft.Text("--", size=12, weight=ft.FontWeight.BOLD)
    vram_text = ft.Text("--", size=12, weight=ft.FontWeight.BOLD)

    status_bar = ft.Text("", size=12)
    perf_bar = ft.Text("⚡ TTFT: - • ⏱️ Gen: - • 📝 chars: - • 🔢 tokens: -", size=12, italic=True)
    tps_bar = ft.Text("Session TPS: --", size=12)

    async def render_chat():
        chat_container.controls.clear()
        active_path = tree.get_active_path()
        if not active_path:
            chat_container.controls.append(
                ft.Container(
                    content=ft.Column([
                        ft.Text("ERNIE Desktop", size=32, weight=ft.FontWeight.BOLD),
                        ft.Text("Start a conversation with your local ERNIE", size=18, color=ft.Colors.SECONDARY),
                    ], horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                    alignment=ft.alignment.center,
                    expand=True
                )
            )
        else:
            for node in active_path:
                is_user = node.role == "user"
                is_search = node.role == "search"

                content_controls = []
                if is_search:
                    content_controls.append(ft.Text(f"🔍 Search: {node.query}", weight=ft.FontWeight.BOLD))
                    for res in node.results:
                        content_controls.append(ft.Column([
                            ft.Text(res['name'], weight=ft.FontWeight.BOLD, size=14),
                            ft.Text(res['url'], color=ft.Colors.BLUE, size=12),
                            ft.Text(res['snippet'], size=12),
                        ], spacing=2))
                else:
                    content_controls.append(ft.Markdown(
                        node.content,
                        selectable=True,
                        extension_set=ft.MarkdownExtensionSet.GITHUB_WEB,
                        code_theme="github",
                        expand=True
                    ))

                actions = ft.Row(spacing=10)
                if node.parent_id:
                    parent = tree.messages[node.parent_id]
                    if len(parent.children) > 1:
                        idx = parent.children.index(node.id)

                        async def make_go_prev(p, current_idx):
                            async def go_prev(e):
                                p.active_child_index = (current_idx - 1) % len(p.children)
                                leaf_id = p.children[p.active_child_index]
                                while tree.messages[leaf_id].children:
                                    leaf_node = tree.messages[leaf_id]
                                    leaf_id = leaf_node.children[leaf_node.active_child_index]
                                tree.current_leaf = leaf_id
                                await render_chat()
                            return go_prev

                        async def make_go_next(p, current_idx):
                            async def go_next(e):
                                p.active_child_index = (current_idx + 1) % len(p.children)
                                leaf_id = p.children[p.active_child_index]
                                while tree.messages[leaf_id].children:
                                    leaf_node = tree.messages[leaf_id]
                                    leaf_id = leaf_node.children[leaf_node.active_child_index]
                                tree.current_leaf = leaf_id
                                await render_chat()
                            return go_next

                        actions.controls.extend([
                            ft.IconButton(ft.Icons.CHEVRON_LEFT, on_click=await make_go_prev(parent, idx), icon_size=16, padding=0),
                            ft.Text(f"{idx+1}/{len(parent.children)}", size=12),
                            ft.IconButton(ft.Icons.CHEVRON_RIGHT, on_click=await make_go_next(parent, idx), icon_size=16, padding=0),
                        ])

                if node.role == "model":
                    async def make_regenerate(nid):
                        async def regenerate(e):
                            target_node = tree.messages[nid]
                            parent_id = target_node.parent_id
                            if not parent_id: return
                            tree.current_leaf = parent_id
                            new_model_msg = tree.add_message("model", "", get_next_id())
                            await render_chat()
                            await stream_response(new_model_msg)
                        return regenerate

                    actions.controls.append(ft.TextButton("Regenerate", icon=ft.Icons.REFRESH, on_click=await make_regenerate(node.id)))

                chat_container.controls.append(
                    ft.Container(
                        content=ft.Column([
                            ft.Container(
                                content=ft.Text("User" if is_user else ("ERNIE" if node.role == "model" else "Search"), color=ft.Colors.WHITE, size=10),
                                bgcolor=ft.Colors.BLUE if is_user else (ft.Colors.GREEN if node.role == "model" else ft.Colors.ORANGE),
                                padding=ft.padding.symmetric(horizontal=8, vertical=2),
                                border_radius=10,
                            ),
                            ft.Column(content_controls, spacing=10),
                            actions if actions.controls else ft.Container()
                        ], spacing=5),
                        padding=15,
                        bgcolor=ft.Colors.GREY_100 if is_user else ft.Colors.WHITE,
                        border=ft.border.all(1, ft.Colors.GREY_200) if not is_user else None,
                        border_radius=10,
                        margin=ft.margin.symmetric(vertical=5, horizontal=10),
                    )
                )
        await page.update_async()

    async def stream_response(model_node):
        nonlocal session_tokens_decoded, session_generation_time_ms

        # Add a placeholder control for the streaming response
        response_md = ft.Markdown(
            "",
            selectable=True,
            extension_set=ft.MarkdownExtensionSet.GITHUB_WEB,
            code_theme="github",
            expand=True
        )

        chat_container.controls.append(
            ft.Container(
                content=ft.Column([
                    ft.Container(
                        content=ft.Text("ERNIE", color=ft.Colors.WHITE, size=10),
                        bgcolor=ft.Colors.GREEN,
                        padding=ft.padding.symmetric(horizontal=8, vertical=2),
                        border_radius=10,
                    ),
                    ft.Column([response_md], spacing=10),
                ], spacing=5),
                padding=15,
                bgcolor=ft.Colors.WHITE,
                border=ft.border.all(1, ft.Colors.GREY_200),
                border_radius=10,
                margin=ft.margin.symmetric(vertical=5, horizontal=10),
            )
        )
        await page.update_async()

        active_path = tree.get_active_path()
        prompt = ""
        for n in active_path[:-1]:
            if n.role == "user": prompt += f"USER: {n.llm_content}\n"
            elif n.role == "model": prompt += f"ASSISTANT: {n.content}\n"
        prompt += "ASSISTANT:"

        t_start = time.time()
        t_first = 0
        char_count = 0

        async with httpx.AsyncClient() as client:
            try:
                async with client.stream("POST", f"{MODEL_SERVER_URL}/completion", json={
                    "prompt": prompt,
                    "stream": True,
                    "temperature": 0.7,
                    "n_predict": 1024,
                }, timeout=None) as response:
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = json.loads(line[6:])
                            if "content" in data:
                                if not t_first: t_first = time.time()
                                model_node.content += data["content"]
                                char_count += len(data["content"])

                                if char_count % 5 == 0:
                                    response_md.value = model_node.content
                                    ttft = f"{t_first - t_start:.2f}s" if t_first else "-"
                                    perf_bar.value = f"⚡ TTFT: {ttft} • ⏱️ Gen: {time.time()-t_start:.2f}s • 📝 chars: {char_count}"
                                    await page.update_async()
                            if data.get("stop"): break
            except Exception as e:
                await update_status_bar(f"Error: {str(e)}", ft.Colors.RED)

        t_end = time.time()
        ttft = f"{t_end - t_start:.2f}s" if t_first else "-"
        perf_bar.value = f"⚡ TTFT: {ttft} • ⏱️ Gen: {t_end-t_start:.2f}s • 📝 chars: {char_count}"

        gen_time = t_end - (t_first or t_start)
        session_generation_time_ms += gen_time * 1000
        approx_tokens = char_count // CHARS_PER_TOKEN
        session_tokens_decoded += approx_tokens
        if session_generation_time_ms > 0:
            tps = session_tokens_decoded / (session_generation_time_ms / 1000)
            tps_bar.value = f"Session TPS: {tps:.2f} ({session_tokens_decoded} tok)"

        await render_chat()
        await page.update_async()

    async def send_click(e):
        text = chat_input.value.strip()
        if not text and not loaded_documents: return

        context = ""
        if loaded_documents:
            context += "Loaded Documents:\n"
            for doc in loaded_documents:
                context += f"[File: {doc['name']}]\nContent:\n{doc['content']}\n"

        if pending_search_contexts:
            context += "Web Search Results:\n"
            for ctx in pending_search_contexts:
                context += ctx + "\n"
            pending_search_contexts.clear()

        user_content = context + text
        tree.add_message("user", text or "📎 Attached documents", get_next_id(), llm_content=user_content)
        chat_input.value = ""
        await render_chat()

        model_msg = tree.add_message("model", "", get_next_id())
        await stream_response(model_msg)

    async def search_click(e):
        text = chat_input.value.strip()
        if not text: return
        await update_status_bar("Searching the web...")
        async with httpx.AsyncClient() as client:
            try:
                r = await client.post(f"{SEARCH_API_URL}/search/web", json={"query": text, "count": 5})
                if r.status_code == 200:
                    data = r.json()
                    results = data.get("results", [])
                    context = "Search Results:\n" + "\n".join([f"[{i+1}] {res['name']}\n{res['snippet']}" for i, res in enumerate(results)])
                    tree.add_message("search", "", get_next_id(), query=text, results=results)
                    pending_search_contexts.append(context)
                    chat_input.value = ""
                    await render_chat()
                    await update_status_bar("Search complete. Send to include in context.", ft.Colors.GREEN)
                else:
                    await update_status_bar(f"Search failed: {r.status_code}", ft.Colors.RED)
            except Exception as ex:
                await update_status_bar(f"Search error: {str(ex)}", ft.Colors.RED)

    # Input area
    chat_input = ft.TextField(
        hint_text="Message ERNIE...",
        expand=True,
        multiline=True,
        min_lines=1,
        max_lines=5,
        on_submit=send_click,
        border_color=ft.Colors.GREY_300,
    )

    # File picker
    async def on_file_result(e):
        if e.files:
            for f in e.files:
                await update_status_bar(f"Processing {f.name}...")
                content = ""
                try:
                    if f.name.endswith(".pdf"):
                        reader = PdfReader(f.path)
                        content = "\n".join([page.extract_text() for page in reader.pages])
                    elif f.name.endswith(".docx"):
                        doc = Document(f.path)
                        content = "\n".join([p.text for p in doc.paragraphs])
                    else: # Text
                        with open(f.path, "r") as tf:
                            content = tf.read()
                    loaded_documents.append({"name": f.name, "content": content, "size": f.size})
                    await update_docs_tray()
                except Exception as ex:
                    await update_status_bar(f"Error processing {f.name}: {str(ex)}", ft.Colors.RED)
            await update_status_bar("Files loaded.", ft.Colors.GREEN)

    file_picker = ft.FilePicker()
    file_picker.on_result = on_file_result
    page.overlay.append(file_picker)

    docs_tray = ft.Row(wrap=True, spacing=5)
    async def update_docs_tray():
        docs_tray.controls.clear()
        for i, doc in enumerate(loaded_documents):
            async def make_remove(idx):
                async def remove(e):
                    loaded_documents.pop(idx)
                    await update_docs_tray()
                return remove
            docs_tray.controls.append(
                ft.Chip(
                    label=ft.Text(doc['name'], size=10),
                    on_delete=await make_remove(i),
                )
            )
        docs_tray.visible = len(loaded_documents) > 0
        await page.update_async()

    # Sidebar
    sessions_list = ft.ListView(expand=True, spacing=5)

    async def save_chat(e):
        if not tree.root: return
        session_id = str(int(time.time()))
        name = f"Chat {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        page.client_storage.set(f"session_{session_id}", tree.to_dict())

        sessions = page.client_storage.get("sessions_index") or []
        sessions.append({"id": session_id, "name": name})
        page.client_storage.set("sessions_index", sessions)
        await load_sessions_index()

    async def load_sessions_index():
        sessions = page.client_storage.get("sessions_index") or []
        sessions_list.controls.clear()
        for s in sessions:
            async def make_load_sess(sid, sname):
                async def load_sess(e):
                    nonlocal tree
                    data = page.client_storage.get(f"session_{sid}")
                    if data:
                        tree = ConversationTree.from_dict(data)
                        await render_chat()
                        await update_status_bar(f"Loaded {sname}")
                return load_sess

            async def make_delete_sess(sid):
                async def delete_sess(e):
                    page.client_storage.remove(f"session_{sid}")
                    sess = page.client_storage.get("sessions_index")
                    page.client_storage.set("sessions_index", [x for x in sess if x['id'] != sid])
                    await load_sessions_index()
                return delete_sess

            sessions_list.controls.append(
                ft.ListTile(
                    title=ft.Text(s['name'], size=14),
                    on_click=await make_load_sess(s['id'], s['name']),
                    trailing=ft.IconButton(ft.Icons.DELETE_OUTLINE, on_click=await make_delete_sess(s['id']), icon_size=18),
                )
            )
        await page.update_async()

    async def new_chat(e):
        nonlocal tree
        tree = ConversationTree()
        loaded_documents.clear()
        await update_docs_tray()
        await render_chat()

    def toggle_theme(e):
        page.theme_mode = ft.ThemeMode.DARK if page.theme_mode == ft.ThemeMode.LIGHT else ft.ThemeMode.LIGHT
        page.update()

    async def open_settings(e):
        settings_modal.open = True
        await page.update_async()

    sidebar = ft.Container(
        content=ft.Column([
            ft.Text("ERNIE Desktop", size=20, weight=ft.FontWeight.BOLD),
            ft.ElevatedButton("New Chat", icon=ft.Icons.ADD, on_click=new_chat, width=200),
            ft.Divider(),
            ft.Text("Sessions", size=14, weight=ft.FontWeight.BOLD),
            sessions_list,
            ft.Divider(),
            ft.Row([
                ft.IconButton(ft.Icons.SETTINGS, on_click=open_settings),
                ft.IconButton(ft.Icons.DARK_MODE, on_click=toggle_theme),
                ft.ElevatedButton("Save Chat", on_click=save_chat),
            ])
        ]),
        width=250,
        bgcolor=ft.Colors.GREY_50,
        padding=20,
        border=ft.border.only(right=ft.border.BorderSide(1, ft.Colors.GREY_300))
    )

    # Settings Modal
    model_dropdown = ft.Dropdown(label="Model Selection", expand=True)
    async def load_models(e=None):
        async with httpx.AsyncClient() as client:
            try:
                r = await client.get(f"{SEARCH_API_URL}/models")
                if r.status_code == 200:
                    data = r.json()
                    model_dropdown.options = [ft.dropdown.Option(m['path'], m['name']) for m in data['models']]
                    current = data.get('current_model')
                    if current: model_dropdown.value = current
                    await page.update_async()
            except: pass

    async def switch_model(e):
        if not model_dropdown.value: return
        await update_status_bar("Switching model...")
        async with httpx.AsyncClient() as client:
            try:
                r = await client.post(f"{SEARCH_API_URL}/models/switch", json={"model_path": model_dropdown.value}, timeout=60)
                if r.status_code == 200:
                    await update_status_bar("Model switched.", ft.Colors.GREEN)
                    settings_modal.open = False
                    await page.update_async()
                else:
                    await update_status_bar("Failed to switch model.", ft.Colors.RED)
            except Exception as ex:
                await update_status_bar(f"Error: {str(ex)}", ft.Colors.RED)

    settings_modal = ft.AlertDialog(
        title=ft.Text("Settings"),
        content=ft.Column([
            ft.Row([model_dropdown, ft.IconButton(ft.Icons.REFRESH, on_click=load_models)]),
            ft.ElevatedButton("Switch Model", on_click=switch_model),
            ft.Slider(min=0, max=2, value=0.7, divisions=20),
            ft.TextField(label="Max Tokens", value="1024", keyboard_type=ft.KeyboardType.NUMBER),
        ], height=300, spacing=20),
    )
    page.overlay.append(settings_modal)

    # Main Layout
    top_bar = ft.Container(
        content=ft.Row([
            ft.Row([model_status_dot, ft.Text("Model Server", size=12)]),
            ft.Row([api_status_dot, ft.Text("API Server", size=12)]),
            ft.VerticalDivider(),
            ft.Row([ft.Text("Power", size=10), power_text]),
            ft.Row([ft.Text("RAM", size=10), ram_text]),
            ft.Row([ft.Text("CPU", size=10), cpu_text]),
            ft.Row([ft.Text("Temp", size=10), temp_text]),
            ft.Row([ft.Text("VRAM", size=10), vram_text]),
        ], spacing=15),
        padding=10,
        border=ft.border.only(bottom=ft.border.BorderSide(1, ft.Colors.GREY_300))
    )

    async def on_search_click(e): await search_click(e)
    async def on_send_click(e): await send_click(e)
    async def on_attach_click(e): await file_picker.pick_files(allow_multiple=True)

    bottom_area = ft.Container(
        content=ft.Column([
            docs_tray,
            ft.Row([
                ft.ElevatedButton("Search", on_click=on_search_click, bgcolor=ft.Colors.BLUE, color=ft.Colors.WHITE),
                chat_input,
                ft.IconButton(ft.Icons.ATTACH_FILE, on_click=on_attach_click),
                ft.IconButton(ft.Icons.SEND, on_click=on_send_click, icon_color=ft.Colors.BLUE),
            ]),
            ft.Row([status_bar, ft.Container(expand=True), perf_bar, tps_bar]),
        ], spacing=10),
        padding=20,
        border=ft.border.only(top=ft.border.BorderSide(1, ft.Colors.GREY_300)),
        bgcolor=ft.Colors.WHITE
    )

    page.add(
        ft.Row([
            sidebar,
            ft.Column([
                top_bar,
                chat_container,
                bottom_area
            ], expand=True, spacing=0)
        ], expand=True)
    )

    # Initial actions
    try:
        await load_sessions_index()
    except:
        pass
    await load_models()
    asyncio.create_task(health_telemetry_loop())
    await render_chat()

ft.app(target=main)
